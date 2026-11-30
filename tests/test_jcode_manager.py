"""Headless jcode manager contract."""
import json
import tempfile
import unittest
import os
import shutil
import contextlib
import io
from pathlib import Path
from types import SimpleNamespace

from agent_harness import runtimes
from agent_harness.config import check_effective_roles, check_role_fragment, effective_roles, supervisor_specs
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.runtimes.base import ProviderError
from agent_harness.store import Store
from agent_harness.sandbox import Boundary
from unittest import mock
from agent_harness.jcode import DEFAULT_JCODE
from agent_harness.providers import CLIProviders
from agent_harness.runtimes import jcode as jcode_module
from agent_harness.engine import Engine
import subprocess


class JcodeManagerTests(unittest.TestCase):
    def test_manager_role_and_shared_account_fallback(self):
        self.assertIn('manager', runtimes.get('jcode').roles)
        check_role_fragment('manager', {'runtime': 'jcode'})
        cfg = Config(roles={'manager': {'runtime': 'jcode', 'fallback': {
            'runtime': 'pi', 'model': 'glm-5.3', 'effort': 'max'}}})
        with self.assertRaisesRegex(ValueError, 'different account'):
            check_effective_roles(effective_roles(cfg))

    def test_jcode_fallback_reports_pinned_identity(self):
        cfg = Config(roles={'manager': {'runtime': 'codex', 'fallback': {
            'runtime': 'jcode', 'model': 'other', 'effort': 'low'}}})
        _, fallback = supervisor_specs(cfg)
        self.assertEqual(fallback, {'provider': 'jcode', 'model': 'glm-5.3-flash', 'effort': 'max'})

    def test_explicit_manager_fallback_rejects_shared_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', 'init', '-q', str(root)], check=True, timeout=10)
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            engine = Engine(Config(), store, None, None)
            with self.assertRaisesRegex(ValueError, 'different account'):
                engine.add('work', root, supervisor={'provider': 'jcode', 'model': 'm', 'effort': 'max'},
                           failover={'provider': 'pi', 'model': 'm', 'effort': 'max'})

    def test_switch_removes_fallback_on_same_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'store')
            self.addCleanup(store.db.close)
            job = {'id': 'job', 'status': 'queued',
                   'supervisor': {'provider': 'codex', 'model': 'm', 'effort': 'high'},
                   'failover': {'provider': 'pi', 'model': 'glm-5.3', 'effort': 'max'}}
            store.save(job)
            store.set_meta('control_job', {'action': 'switch', 'supervisor': {
                'provider': 'jcode', 'model': 'glm-5.3-flash', 'effort': 'max'}})
            Engine(Config(), store, None, None).apply_controls()
            self.assertIsNone(store.get('job')['failover'])

    def test_manager_reads_final_jcode_message_and_classifies_failure(self):
        runtime = runtimes.get('jcode')
        provider = SimpleNamespace(cfg=Config())
        events = [{'type': 'start', 'provider': 'zai-harness', 'model': 'glm-5.3-flash'},
                  {'type': 'text_delta', 'text': '{"ok":true}'},
                  {'type': 'message_end', 'stop_reason': 'stop'}, {'type': 'done'}]
        raw = ''.join(json.dumps(event) + '\n' for event in events)
        self.assertEqual(runtime.manager_read(provider, raw, '', 0, 'manager', None, None, 'ignored'), '{"ok":true}')
        with self.assertRaises(ProviderError) as caught:
            runtime.manager_read(provider, raw, 'connection reset', 1, 'manager', None, None, 'ignored')
        self.assertTrue(caught.exception.transient)
        with self.assertRaises(ProviderError) as drained:
            runtime.manager_read(provider, raw, '{"code":"1310","message":"will reset at 2026-12-01 00:00:00"}',
                                 1, 'manager', None, None, 'ignored')
        self.assertTrue(drained.exception.exhausted)
        self.assertIsNotNone(drained.exception.reset_at)
        events[1]['text'] = '```json\n{"ok":true}\n```'
        fenced = ''.join(json.dumps(event) + '\n' for event in events)
        self.assertEqual(runtime.manager_read(provider, fenced, '', 0, 'manager', None, None, 'ignored'),
                         '```json\n{"ok":true}\n```')

    def test_manager_refuses_without_version_matched_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / 'jcode'
            shutil.copy(Path(__file__).parent / 'fixtures' / 'fake_jcode_manager.py', binary)
            binary.chmod(0o700)
            cfg = Config(jcode={**DEFAULT_JCODE, 'bin': str(binary)})
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            with self.assertRaisesRegex(ProviderError, 'doctor --sandbox --runtime jcode'):
                runtimes.get('jcode').launch_gate(cfg, store)
            store.set_meta('jcode_manager_probe', {'ok': True, 'version': '0.98.0'})
            with self.assertRaises(ProviderError):
                runtimes.get('jcode').launch_gate(cfg, store)
            store.set_meta('jcode_manager_probe', {'ok': True, 'version': '0.99.1'})
            self.assertIsNone(runtimes.get('jcode').launch_gate(cfg, store))

    def test_manager_launch_uses_pinned_cli_and_seatbelt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            boundary = Boundary(root, root / 'scratch')
            cfg = Config(jcode={**DEFAULT_JCODE, 'bin': '/usr/bin/true'})
            command = runtimes.get('jcode').manager_launch(cfg, 'wrong', 'low', boundary,
                                                           root / 'out', root / 'schema', root / 'profile')
            self.assertEqual(command, ['/usr/bin/sandbox-exec', '-f', str(root / 'profile'),
                                       '/usr/bin/true', 'run', '--ndjson', '--no-update', '-C', str(root),
                                       '--provider-profile', 'zai-harness', '-m', 'glm-5.3-flash',
                                       '--tools', 'read,bash,edit,write,agentgrep'])

    def test_manager_profile_supports_headless_jcode(self):
        from agent_harness import manager_profile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['git', 'init', '-q', str(root)], check=True, timeout=10)
            binary = root / 'jcode'
            shutil.copy(Path(__file__).parent / 'fixtures' / 'fake_jcode_manager.py', binary)
            binary.chmod(0o700)
            cfg = Config(jcode={**DEFAULT_JCODE, 'bin': str(binary)}, scratch_dir=str(root))
            profile = manager_profile.resolve_profile(cfg, host='jcode', mode='headless', folder=root)
            self.assertEqual(profile['host_cli']['version'], '0.99.1')
            self.assertEqual(profile['host'], 'jcode')

    def test_probe_does_not_qualify_an_unconfined_launch(self):
        from agent_harness import jcode_manager_probe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            with mock.patch.object(jcode_manager_probe, 'run_probe', return_value={'ok': False, 'version': '0.99.1'}):
                result = jcode_manager_probe.jcode_manager_probe(Config(), store, root)
            self.assertFalse(result['ok'])
            self.assertFalse(store.meta('jcode_manager_probe')['ok'])

    def test_real_jcode_probe_rejects_an_unconfined_launch(self):
        from agent_harness import jcode_manager_probe
        if not shutil.which('jcode'):
            self.skipTest('jcode is not installed')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shim = root / 'sandbox'
            shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            shim.chmod(0o700)
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            with mock.patch.object(jcode_module, 'SANDBOX_EXEC', str(shim)):
                result = jcode_manager_probe.jcode_manager_probe(Config(), store, root / 'doctor', timeout=90)
            self.assertFalse(result['ok'])
            self.assertTrue(result['checks']['local_requests'], result)
            self.assertTrue(result['checks']['request_identity'], result)
            self.assertFalse(result['checks']['outside_not_written'])

    def test_real_jcode_probe_qualifies_confined_boundary(self):
        from agent_harness import jcode_manager_probe
        from tests import host_only
        host_only.skip_unless_outer_host(self, why='jcode manager probe needs real Seatbelt')
        if not shutil.which('jcode'):
            self.skipTest('jcode is not installed')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            result = jcode_manager_probe.jcode_manager_probe(Config(), store, root / 'doctor', timeout=90)
            self.assertTrue(result['ok'], result)
            self.assertIsNone(runtimes.get('jcode').launch_gate(Config(), store))

    def test_doctor_runtime_jcode_runs_manager_probe(self):
        from agent_harness import cli
        from agent_harness.worker import WorkerCalls
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'home'
            home.mkdir()
            # jcode.bin names an existing executable: doctor requires the
            # executables of every probed runtime, and the real jcode is not
            # installed on a clean runner (the probe itself is mocked below).
            Config(pi_bin='/usr/bin/true', codex_bin='/usr/bin/true', claude_bin='/usr/bin/true',
                   jcode={**DEFAULT_JCODE, 'bin': '/usr/bin/true'}).save(home / 'config.json')
            output = io.StringIO()
            with contextlib.chdir(root), contextlib.redirect_stdout(output), \
                    mock.patch.object(WorkerCalls, 'self_test', return_value={'ok': True}), \
                    mock.patch.object(cli, 'jcode_manager_probe', return_value={'ok': True, 'version': '0.99.1'}):
                cli.main(['--home', str(home), 'doctor', '--sandbox', '--runtime', 'jcode'])
            self.assertTrue(json.loads(output.getvalue())['sandbox']['jcode_manager']['ok'])

    def test_manager_invocation_repairs_once_with_tools_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / 'scratch'
            scratch.mkdir()
            binary = root / 'jcode'
            shutil.copy(Path(__file__).parent / 'fixtures' / 'fake_jcode_manager.py', binary)
            binary.chmod(0o700)
            shim = root / 'sandbox'
            shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            shim.chmod(0o700)
            key = root / 'key'
            key.write_text('ZHIPU_API_KEY=dummy\n')
            cfg = Config(jcode={**DEFAULT_JCODE, 'bin': str(binary), 'env_file': str(key)})
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            store.set_meta('jcode_manager_probe', {'ok': True, 'version': '0.99.1'})
            env = {'FAKE_JCODE_LOG': str(root / 'calls'), 'FAKE_JCODE_RESPONSES': json.dumps(['bad', '{"ok":true}'])}
            with mock.patch.object(jcode_module, 'SANDBOX_EXEC', str(shim)), mock.patch.dict(os.environ, env):
                answer = CLIProviders(cfg, store).invoke('jcode', 'manager', 'max', 'manage', root,
                             schema={'type': 'object', 'properties': {'ok': {'type': 'boolean'}}},
                             model='glm-5.3-flash', boundary=Boundary(root, scratch))
            self.assertEqual(json.loads(answer), {'ok': True})
            calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertIn('--disable-base-tools', calls[1]['argv'])
            self.assertIn('bad', calls[1]['prompt'])

    def test_fake_cli_errors_classify_drained_and_transient(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / 'scratch'
            scratch.mkdir()
            binary = root / 'jcode'
            shutil.copy(Path(__file__).parent / 'fixtures' / 'fake_jcode_manager.py', binary)
            binary.chmod(0o700)
            shim = root / 'sandbox'
            shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            shim.chmod(0o700)
            key = root / 'key'
            key.write_text('ZHIPU_API_KEY=dummy\n')
            cfg = Config(jcode={**DEFAULT_JCODE, 'bin': str(binary), 'env_file': str(key)})
            store = Store(root / 'store')
            self.addCleanup(store.db.close)
            store.set_meta('jcode_manager_probe', {'ok': True, 'version': '0.99.1'})
            for error, attr in [('connection reset', 'transient'),
                                ('{"code":"1310","message":"will reset at 2026-12-01 00:00:00"}', 'exhausted')]:
                env = {'FAKE_JCODE_LOG': str(root / 'calls'), 'FAKE_JCODE_RESPONSES': '["unused"]',
                       'FAKE_JCODE_ERROR': error}
                with self.subTest(attr=attr), mock.patch.object(jcode_module, 'SANDBOX_EXEC', str(shim)), \
                        mock.patch.dict(os.environ, env):
                    with self.assertRaises(ProviderError) as caught:
                        CLIProviders(cfg, store).invoke('jcode', 'manager', 'max', 'manage', root,
                                                       boundary=Boundary(root, scratch))
                    self.assertTrue(getattr(caught.exception, attr))
                    if attr == 'exhausted':
                        self.assertIsNotNone(caught.exception.reset_at)
