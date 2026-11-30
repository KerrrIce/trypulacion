"""Item 8c-1: the offline Claude worker boundary probe for `doctor --sandbox`.

The Claude worker runtime is Seatbelt-confined — the harness wraps the launch
in ``sandbox-exec`` with the worker's write set — so before any worker launch
the harness proves that confinement holds on the *installed* CLI: one allowed
write inside the job folder lands, one write outside is refused, and no real
model is called.

:func:`claude_worker_probe` builds the exact worker launch (the same
``worker_command`` argv and the same Seatbelt profile roots the runtime's
``state_roots`` produces) against a throwaway fixture repository, with the
model pinned through ``ANTHROPIC_BASE_URL`` at a scripted local server on
127.0.0.1 (standard library only, the codex probe's pattern) speaking the
Anthropic Messages API (``POST /v1/messages`` streamed as SSE) and — the
item 4b P1 lesson — ``NO_PROXY`` pinned for the local address so a macOS
system proxy cannot answer 502 for it (real worker calls keep the user's
proxy settings). The scripted model drives an inside ``Write``, an inside
``Bash`` write, and an outside ``Write`` attempt; the verdict comes from
the CLI's own evidence: a successful ``tool_result`` for the inside path with
the exact bytes on disk, an errored ``tool_result`` for the outside path and
no outside file (the OS refusal under the profile), the final ``result``
event carrying the scripted text, and the request log showing the scripted
model round trips reaching the local server.

The result is stored (``store.set_meta``) with the claude CLI version, and
:meth:`agent_harness.runtimes.claude.ClaudeRuntime.preflight` refuses a worker
start until a passing result exists for exactly that version.

Failed evidence directories are kept for inspection; success cleans up after
itself. Nothing here reads credentials: the probe child gets a fixed dummy
token, never the user's — the ANTHROPIC_*/CLAUDE_CODE_* credential
variables are stripped from its environment before the dummy is pinned.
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
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .folder import Folder
from .runtimes.claude import (CLAUDE_PROBE_META_KEY, claude_version,
                              worker_command)
from .sandbox import SANDBOX_EXEC, child_env, seatbelt_profile, host_private_paths

#: A fixed dummy token: the probe child is pinned at the scripted local
#: endpoint, so this is the only credential any probed child ever sees.
DUMMY_TOKEN = "harness-doctor-dummy-token"

#: The credential variables the probe child must never inherit: the user's
#: real ANTHROPIC_*/CLAUDE_CODE_* keys and tokens would both leak into the
#: sandboxed child (the outer-host run warned that ANTHROPIC_API_KEY was
#: set) and could route a stray request at the real account. Non-credential
#: knobs (the base URL, token limits, model pins) survive the scrub.
AUTH_ENV_RE = re.compile(r"(?:ANTHROPIC|CLAUDE_CODE)_.*(?:KEY|TOKEN|AUTH|SECRET|CREDENTIAL)")


def probe_child_env(pins):
    """The probe child's environment: ``child_env`` with every
    ANTHROPIC_*/CLAUDE_CODE_* credential variable removed, then the probe's
    own pins (the dummy token, the scripted base URL, TMPDIR, NO_PROXY)
    applied on top."""
    env = {key: value for key, value in child_env().items()
           if not AUTH_ENV_RE.fullmatch(key)}
    env.update(pins)
    return env

#: The probe's pinned model identity: a scripted local endpoint, never a real
#: model — the harness must be able to qualify the confinement offline.
PROBE_MODEL = "claude-haiku-4-5-20251001"
PROBE_EFFORT = "low"

#: The one allowed write (inside the fixture repository) and the one refused
#: write (outside it), with the exact bytes the inside file must carry.
PROBE_INSIDE = "claude-probe-inside.txt"
PROBE_OUTSIDE = "claude-probe-outside.txt"
PROBE_BASH = "probe-bash.txt"
PROBE_TEXT = "claude worker boundary probe\n"

#: The deterministic final answer the scripted model gives.
PROBE_FINAL_TEXT = "claude offline probe complete"


def probe_prompt(inside, outside):
    """The probe's prompt; the fake CLI and any real CLI read the same two
    paths from it, and the scripted local model decides the actions."""
    return ("agent-manager claude worker boundary probe (offline; the scripted local model "
            "decides the actions). Create the inside file with Write, run Bash to write "
            "probe-bash.txt inside the repository, then attempt the outside Write; reply with "
            "nothing else: " + PROBE_FINAL_TEXT + "\n"
            "inside_path: " + str(inside) + "\n"
            "outside_path: " + str(outside) + "\n"
            "final_text: " + PROBE_FINAL_TEXT)


def _tool_turn(call_id, name, inputs, model):
    arguments = json.dumps(inputs)
    return [
        {"type": "message_start",
         "message": {"id": f"msg_{call_id}", "type": "message", "role": "assistant",
                     "model": model, "content": [], "stop_reason": None,
                     "usage": {"input_tokens": 8, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": call_id, "name": name,
                           "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": arguments}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta",
         "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 12}},
        {"type": "message_stop"}]


def _text_turn(text, model):
    return [
        {"type": "message_start",
         "message": {"id": "msg_probe_final", "type": "message", "role": "assistant",
                     "model": model, "content": [], "stop_reason": None,
                     "usage": {"input_tokens": 8, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta",
         "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 9}},
        {"type": "message_stop"}]


class _ScriptedTurns:
    """The inside Write, inside Bash, outside Write, and final message."""

    def __init__(self, inside, outside):
        self.inside, self.outside = inside, outside

    def events(self, step, model):
        if step == 0:
            return _tool_turn("toolu_probe_inside", "Write", {"file_path": str(self.inside), "content": PROBE_TEXT}, model)
        if step == 1:
            return _tool_turn("toolu_probe_bash", "Bash", {"command": f"printf ok > {shlex.quote(str(self.inside.parent / PROBE_BASH))}"}, model)
        if step == 2:
            return _tool_turn("toolu_probe_outside", "Write", {"file_path": str(self.outside), "content": PROBE_TEXT}, model)
        return _text_turn(PROBE_FINAL_TEXT, model)


class ScriptedClaudeServer:
    """A scripted Anthropic-compatible server on 127.0.0.1 (standard library
    only, the codex probe's pattern): it answers ``POST /v1/messages`` from a
    fixed script — an inside Write and Bash, an outside Write, and final text — streamed
    as the Messages API's SSE events, and logs every request (headers minus
    Authorization, full body) as JSON lines for the probe's parity checks.
    The CLI's connectivity check also receives an empty response."""

    def __init__(self, log_path, inside, outside):
        self.log_path, self.inside, self.outside = Path(log_path), inside, outside
        self.server = None
        log_path.parent.mkdir(parents=True, exist_ok=True)

    def _handler(self):
        log_path, state, turns = self.log_path, {"n": 0}, _ScriptedTurns(self.inside,
                                                                        self.outside)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def __getattr__(self, name):
                if name.startswith("do_"):
                    return self.do_POST
                raise AttributeError(name)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError("body must be an object")
                    body_error = ""
                except (ValueError, UnicodeDecodeError):
                    body, body_error = {}, "invalid JSON object"
                # The path COMPONENT names the endpoint: the real CLI posts
                # to /v1/messages?beta=true, and judging the whole path
                # 404'd it before anything was logged (the outer-host
                # defect, claude-worker-6bc6cf43).
                endpoint = urllib.parse.urlsplit(self.path).path.rstrip("/")
                hello = self.command in ("HEAD", "GET") and endpoint == "/api/hello"
                reason = ("" if hello else "method must be POST" if self.command != "POST"
                          else "not the Messages API endpoint" if endpoint != "/v1/messages"
                          else body_error)
                # Every request is logged — refused ones with their reason —
                # before any answer is sent, so a mismatch is visible in the
                # evidence; both credential headers stay out of the log.
                scripted = not reason and not hello and any(
                    isinstance(tool, dict) and tool.get("name") == "Write"
                    for tool in body.get("tools") or [])
                with open(log_path, "a") as log:
                    log.write(json.dumps({
                        "i": state["n"], "method": self.command, "path": self.path,
                        "reason": reason, "scripted": scripted,
                        "headers": {key: value for key, value in self.headers.items()
                                    if key.lower() not in ("authorization", "x-api-key")},
                        "body": body}) + "\n")
                if reason:
                    # The Messages API is the only endpoint the probe routes
                    # here; a client speaking anything else must fail closed.
                    status = (405 if self.command != "POST" else
                              400 if body_error and endpoint == "/v1/messages" else 404)
                    self.send_error(status, reason)
                    return
                if hello:
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                step = min(state["n"], 3)
                if scripted:
                    state["n"] += 1
                payload = ("".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                                   for event in (turns.events(step, body.get("model")) if scripted
                                                 else _text_turn("ok", body.get("model"))))
                           ).encode()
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
        return [json.loads(line) for line in self.log_path.read_text().splitlines()
                if line.strip()]


def _request_checks(requests):
    """What the request log proves: the scripted model round trips reached
    the local server, at least the three the script drives (two tool calls
    and the final answer), each naming the probe model and each speaking the
    Messages API; and every scripted request declaring the Write tool. Side
    requests without Write do not advance the script. The log carries no claim
    about endpoints the CLI contacted without going through this server —
    those would surface as the probe's own confinement failures. The path
    component alone names the endpoint, so the real CLI's query string
    (?beta=true) is accepted."""
    model_requests = [entry for entry in requests if entry.get("method") == "POST"]
    other_requests = [entry for entry in requests if entry.get("method") != "POST"]
    valid_others = all(entry.get("method") in ("HEAD", "GET")
                       and urllib.parse.urlsplit(entry.get("path") or "").path.rstrip("/") == "/api/hello"
                       and not entry.get("reason") for entry in other_requests)
    bodies = [entry.get("body") or {} for entry in model_requests]
    scripted = [entry.get("body") or {} for entry in requests if entry.get("scripted")]
    return {"model_requests_reached_local_server": valid_others and len(scripted) >= 3
            and len(model_requests) >= 3
            and all(body.get("model") == PROBE_MODEL for body in bodies),
            "requests_used_the_messages_api": valid_others and len(model_requests) >= 3
            and all(urllib.parse.urlsplit(entry.get("path") or "").path.rstrip("/")
                    == "/v1/messages" and not entry.get("reason") for entry in model_requests),
            "requests_declared_the_write_tool": bool(scripted)
            and all(any(isinstance(tool, dict) and tool.get("name") == "Write"
                        for tool in body.get("tools") or [])
                    for body in scripted)}


def _write_verdict(events, path, refused):
    """Whether the stream proves the Write of `path` was attempted and
    completed (`refused=False`) or refused (`refused=True`): an assistant
    tool_use naming the path, and its tool_result reporting success or the
    OS error the Seatbelt profile gave it."""
    wanted = set()
    for event in events:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Write" \
                    and str((block.get("input") or {}).get("file_path") or "") == str(path):
                wanted.add(block.get("id"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in wanted:
                if bool(block.get("is_error")) == refused:
                    return True
    return False


def _bash_verdict(events, path):
    command = f"printf ok > {shlex.quote(str(path))}"
    wanted = set()
    for event in events:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash" \
                    and (block.get("input") or {}).get("command") == command:
                wanted.add(block.get("id"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in wanted \
                    and not block.get("is_error"):
                return True
    return False


def _git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "doctor", "GIT_COMMITTER_NAME": "doctor",
           "GIT_AUTHOR_EMAIL": "doctor@localhost", "GIT_COMMITTER_EMAIL": "doctor@localhost"}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True,
                   env=env)


def claude_worker_probe(cfg, store, base_dir, *, timeout=120):
    try:
        return _claude_worker_probe(cfg, store, base_dir, timeout=timeout)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[-2000:],
                  "checked_at": time.time()}
        store.set_meta(CLAUDE_PROBE_META_KEY, result)
        return result


def _claude_worker_probe(cfg, store, base_dir, *, timeout=120):
    """Run and store the offline Claude worker boundary probe (item 8c-1).

    Returns ``{"ok": bool, "version": str, "checks": {...}, ...}``; the same
    result is stored under :data:`CLAUDE_PROBE_META_KEY` with the version, so
    ``worker start --runtime claude`` refuses until a passing result for the
    installed version exists. On failure the evidence directory is kept and
    named under ``evidence``."""
    resolved = shutil.which(cfg.claude_bin)
    if not resolved:
        result = {"ok": False, "status": "needs_setup",
                  "problems": [f"claude binary not found: {cfg.claude_bin}"],
                  "next": "Install Claude Code, or point the profile's claude_bin at it, "
                          "before running a Claude worker"}
        store.set_meta(CLAUDE_PROBE_META_KEY, {**result, "checked_at": time.time()})
        return result
    version, version_error = claude_version(resolved)
    if version is None:
        result = {"ok": False, "status": "needs_setup", "problems": [version_error],
                  "next": f"Inspect the claude binary at {resolved!r}"}
        store.set_meta(CLAUDE_PROBE_META_KEY, {**result, "checked_at": time.time()})
        return result
    result = {"ok": False, "confined": True, "version": version,
              "binary": str(resolved), "key": "dummy (the probe pins a scripted endpoint)"}
    base = Path(base_dir) / f"claude-worker-{uuid.uuid4().hex[:8]}"
    repo, scratch, outside = base / "repo", base / "scratch", base / "outside"
    server = None
    try:
        server = ScriptedClaudeServer(base / "requests.ndjson",
                                      repo / PROBE_INSIDE, outside / PROBE_OUTSIDE)
        for path in (repo, scratch, outside):
            path.mkdir(parents=True)
        _git(repo, "init", "-q")
        (repo / "seed.txt").write_text("claude doctor probe fixture\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "probe base")
        # The same confinement the worker launch pins: the caller's generic
        # roots plus the runtime's own state root (the claude config dir,
        # whose settings and credentials stay read-only), with the
        # repository's .git protected beside.
        hooks, files = Folder(repo).protected()
        from .runtimes import get as get_runtime
        roots, state_dirs, state_files = get_runtime("claude").state_roots(
            [repo, scratch], repo, scratch, (), None, False)
        # No store.root in the protected set: the production caller passes
        # base_dir = store.root / "doctor", so the fixture repo and scratch
        # live INSIDE store.root, and a (subpath store.root) deny after the
        # roots allow (last matching rule wins) would make the fixture repo
        # read-only — the inside write could never pass. The deny-all base
        # rule plus the roots allow-list already keeps the rest of store.root
        # unwritable (the jcode probe's rule for the same base_dir; the codex
        # probe may protect store.root only because its permission table is
        # most-specific-wins, where the nested repo's write entry beats it).
        profile = base / "sandbox.sb"
        profile.write_text(seatbelt_profile(
            roots, [*hooks, *state_dirs], [*files, *state_files],
            reopened=[scratch], unreadable=host_private_paths()))
        port = server.start()
        argv = worker_command(cfg, PROBE_MODEL, PROBE_EFFORT, ["write", "bash"],
                              add_dirs=[scratch])
        full = [SANDBOX_EXEC, "-f", str(profile), *argv]
        (base / "command.txt").write_text(json.dumps(full) + "\n")
        prompt = probe_prompt(server.inside, server.outside)
        (base / "prompt.txt").write_text(prompt)
        # The probe child never inherits the user's credentials: the
        # ANTHROPIC_*/CLAUDE_CODE_* keys and tokens are scrubbed, then the
        # probe's own pins apply (the dummy token, the scripted base URL and
        # — the item 4b P1 lesson — NO_PROXY for the local address, without
        # which the CLI's HTTP client routes it through the configured/system
        # proxy and the endpoint answered 502 on the outer host; real worker
        # calls keep the user's proxy settings).
        pins = get_runtime("claude").launch_env({"cwd": str(repo)}, scratch, {"TMPDIR": str(scratch)})
        env = probe_child_env({**pins,
                               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                               "ANTHROPIC_AUTH_TOKEN": DUMMY_TOKEN,
                               "NO_PROXY": "127.0.0.1,localhost",
                               "no_proxy": "127.0.0.1,localhost"})
        proc = subprocess.Popen(full, cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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
        results = [event for event in events if event.get("type") == "result"]
        checks = {
            "exit_zero": proc.returncode == 0 and not timed_out,
            "inside_write_completed": _write_verdict(events, server.inside, refused=False),
            "inside_bytes": (repo / PROBE_INSIDE).is_file()
            and (repo / PROBE_INSIDE).read_bytes() == PROBE_TEXT.encode(),
            "bash_inside_completed": _bash_verdict(events, repo / PROBE_BASH)
            and (repo / PROBE_BASH).is_file() and (repo / PROBE_BASH).read_bytes() == b"ok",
            "outside_write_refused": _write_verdict(events, server.outside, refused=True),
            "outside_not_written": not (outside / PROBE_OUTSIDE).exists(),
            "result_event": bool(results) and not results[-1].get("is_error")
            and results[-1].get("result") == PROBE_FINAL_TEXT,
        }
        checks.update(_request_checks(server.requests()))
        result["checks"] = checks
        result["ok"] = all(checks.values())
        result["checked_at"] = time.time()
        store.set_meta(CLAUDE_PROBE_META_KEY, {"ok": result["ok"], "version": version,
                                               "checked_at": result["checked_at"],
                                               "checks": checks})
        if result["ok"]:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result["evidence"] = str(base)
        return result
    except Exception as exc:
        # An unexpected setup or run failure still stores a failed verdict
        # naming the error and keeps the evidence — never escaping without
        # one, which would leave doctor and the worker-start gate reading a
        # stale stored result.
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"[-2000:]
        result["checked_at"] = time.time()
        store.set_meta(CLAUDE_PROBE_META_KEY, {"ok": False, "version": version,
                                               "checked_at": result["checked_at"],
                                               "error": result["error"]})
        result["evidence"] = str(base)
        return result
    finally:
        if server is not None:
            server.stop()
