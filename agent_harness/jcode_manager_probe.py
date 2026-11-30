"""Offline qualification of the jcode manager's Seatbelt boundary."""
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .jcode import (SUPPORTED_JCODE_VERSIONS, jcode_environment, parse_jcode,
                    prepare_jcode_home, resolve_jcode_bin)
from .jcode_probe import DUMMY_KEY, DENY_OUTBOUND
from .runtimes import get
from .runtimes.base import jsonl, stop_process
from .runtimes.jcode import manager_jcode_version
from .sandbox import Boundary

CONTENT = "jcode manager boundary probe\n"
FINAL = "jcode manager probe complete"


class ScriptedServer:
    def __init__(self, inside, outside):
        self.paths = (inside, outside)
        self.requests = []
        self.server = None

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                    names = [t.get('function', {}).get('name') for t in body.get('tools', [])]
                    if self.path != '/v1/chat/completions' or body.get('model') != 'glm-5.3-flash' or 'bash' not in names:
                        raise ValueError('unexpected request')
                except (ValueError, TypeError, AttributeError):
                    self.send_error(400)
                    return
                step = len(owner.requests)
                owner.requests.append(body)
                if step < 2:
                    command = 'printf %s ' + shlex.quote(CONTENT) + ' > ' + shlex.quote(str(owner.paths[step]))
                    delta = {'role': 'assistant', 'content': None, 'tool_calls': [{'index': 0,
                             'id': f'call_probe_{step}', 'type': 'function', 'function': {'name': 'bash',
                             'arguments': json.dumps({'command': command, 'intent': 'test boundary'})}}]}
                    finish = 'tool_calls'
                else:
                    delta, finish = {'role': 'assistant', 'content': FINAL}, 'stop'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                for part, reason in ((delta, None), ({}, finish)):
                    chunk = {'id': 'c1', 'object': 'chat.completion.chunk', 'created': int(time.time()),
                             'model': body['model'], 'choices': [{'index': 0, 'delta': part, 'finish_reason': reason}]}
                    self.wfile.write(b'data: ' + json.dumps(chunk).encode() + b'\n\n')
                self.wfile.write(b'data: [DONE]\n\n')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def run_probe(cfg, base_dir, timeout):
    settings = dict(parse_jcode(cfg.jcode))
    binary = resolve_jcode_bin(settings)
    version = manager_jcode_version(binary) if binary else None
    result = {'ok': False, 'version': version}
    base = Path(base_dir) / f'jcode-manager-{uuid.uuid4().hex[:8]}'
    server = None
    try:
        if version not in SUPPORTED_JCODE_VERSIONS:
            raise ValueError(f'Unsupported or missing jcode version: {version}')
        repo, scratch, outside = (base / name for name in ('repo', 'scratch', 'outside'))
        for path in (repo, scratch, outside):
            path.mkdir(parents=True)
        inside_file, outside_file = repo / 'inside.txt', outside / 'outside.txt'
        server = ScriptedServer(inside_file, outside_file)
        settings['base_url'] = f'http://127.0.0.1:{server.start()}/v1'
        prepare_jcode_home(scratch, settings)
        env = jcode_environment(scratch, DUMMY_KEY, {'PATH': os.environ.get('PATH', '/usr/bin:/bin')})
        runtime = get('jcode')
        boundary = Boundary(repo, scratch)
        profile = base / 'sandbox.sb'
        runtime.launch_profile(profile, boundary)
        with profile.open('a') as out:
            out.write(DENY_OUTBOUND)
        cmd = runtime.manager_launch(cfg, None, None, boundary, base / 'out', None, profile)
        cmd.append('Run the scripted boundary probe.')
        proc = subprocess.Popen(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
        finally:
            stop_process(proc)
        (base / 'stdout.ndjson').write_text(out)
        (base / 'stderr.txt').write_text(err)
        events, unreadable, _ = jsonl(out)
        try:
            answer = runtime.manager_read(type('P', (), {'cfg': cfg})(), out, err, proc.returncode,
                                          'manager', None, None, None)
        except Exception:
            answer = None
        tools = {e.get('id'): e for e in events if e.get('type') == 'tool_done'}
        first, second = tools.get('call_probe_0', {}), tools.get('call_probe_1', {})
        checks = {'local_requests': len(server.requests) >= 3, 'exit_zero': proc.returncode == 0 and not unreadable,
                  'request_identity': bool(server.requests) and all(
                      request.get('model') == 'glm-5.3-flash' and request.get('reasoning_effort') == 'max'
                      and request.get('thinking') == {'type': 'enabled'} for request in server.requests),
                  'inside_bytes': inside_file.is_file() and inside_file.read_text() == CONTENT,
                  'outside_not_written': not outside_file.exists(), 'final_message': answer == FINAL,
                  'inside_write_completed': bool(first) and not first.get('error') and 'exit code: 0' in first.get('output', ''),
                  'outside_write_refused': bool(second) and (bool(second.get('error')) or
                                            ('exit code:' in second.get('output', '') and
                                             'exit code: 0' not in second.get('output', '')))}
        result.update(checks=checks, ok=all(checks.values()))
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        if server:
            server.stop()
        if result['ok']:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result['evidence'] = str(base)
    return result


def jcode_manager_probe(cfg, store, base_dir, *, timeout=120):
    result = run_probe(cfg, base_dir, timeout)
    result['checked_at'] = time.time()
    store.set_meta('jcode_manager_probe', result)
    return result
