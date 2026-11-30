#!/usr/bin/env python3
"""Strict fake of jcode run's manager-facing command and ndjson events."""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ['version', '--json']:
    print(json.dumps({'semver': '0.99.1'}))
    sys.exit(0)

if (len(args) < 11 or args[:3] != ['run', '--ndjson', '--no-update'] or
        args[3] != '-C' or args[5:9] != ['--provider-profile', 'zai-harness', '-m', 'glm-5.3-flash']):
    sys.exit('invalid jcode manager arguments')
if args[9:-1] not in (['--tools', 'read,bash,edit,write,agentgrep'], ['--disable-base-tools']):
    sys.exit('invalid tool selection')
home = Path(os.environ['JCODE_HOME'])
if not (home / 'config.toml').is_file() or os.environ.get('HARNESS_ZAI_KEY') != 'dummy':
    sys.exit('missing isolated config or credential')
log = Path(os.environ['FAKE_JCODE_LOG'])
calls = log.read_text().splitlines() if log.exists() else []
with log.open('a') as out:
    out.write(json.dumps({'argv': args, 'prompt': args[-1], 'home': str(home)}) + '\n')
answers = json.loads(os.environ['FAKE_JCODE_RESPONSES'])
answer = answers[min(len(calls), len(answers) - 1)]
if os.environ.get('FAKE_JCODE_ERROR'):
    print(json.dumps({'type': 'start', 'provider': 'zai-harness', 'model': 'glm-5.3-flash'}))
    print(os.environ['FAKE_JCODE_ERROR'], file=sys.stderr)
    sys.exit(1)
for event in ({'type': 'start', 'provider': 'zai-harness', 'model': 'glm-5.3-flash', 'session_id': 'session_fake'},
              {'type': 'text_delta', 'text': answer}, {'type': 'message_end', 'stop_reason': 'stop'},
              {'type': 'done', 'provider': 'zai-harness', 'model': 'glm-5.3-flash'}):
    print(json.dumps(event))
