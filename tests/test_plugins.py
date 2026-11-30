import ast
import json
import tempfile
import unittest
import contextlib
import io
import os
import subprocess
import sys
from unittest import mock
from pathlib import Path

import agent_harness
from agent_harness.config import Config

ROOT = Path(__file__).resolve().parent.parent


class PluginConfigTests(unittest.TestCase):
    def test_disabled_explicit_graph_commands_and_list_do_not_load_plugin(self):
        code = r'''
import contextlib, io, json, sys
from pathlib import Path
from agent_harness.cli import main
from agent_harness.config import Config
from agent_harness.plugins import plugin
root = Path.cwd()
home = root / 'profile'
home.mkdir()
(home / 'config.json').write_text(json.dumps({'plugins': {'graphify': {'enabled': False}}}))
for argv in (['graph', 'query', '--binding', str(root / 'missing'), '--question', 'x'],
             ['graph', 'prune', '--dry-run'], ['graph', 'prepare']):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            main(['--home', str(home), *argv])
            status = 0
        except SystemExit as exc:
            status = exc.code
    assert status != 0, (argv, status, out.getvalue(), err.getvalue())
    assert 'graphify is disabled (plugins.graphify.enabled)' in out.getvalue() + err.getvalue()
    assert 'agent_harness.plugins.graphify' not in sys.modules
assert plugin('graphify', Config(plugins={'graphify': {'enabled': False}})) is None
out = io.StringIO()
with contextlib.redirect_stdout(out):
    main(['--home', str(home), 'plugins', 'list'])
assert json.loads(out.getvalue())['graphify']['installed'] is None
assert 'agent_harness.plugins.graphify' not in sys.modules
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_graph_status_uses_target_project_switch(self):
        from agent_harness.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'profile'
            home.mkdir()
            (home / 'config.json').write_text(json.dumps({'graphify': {'enabled': True}}))
            cwd, target = root / 'cwd', root / 'target'
            cwd.mkdir()
            target.mkdir()
            config = target / '.trypulacion' / 'config.json'
            config.parent.mkdir()
            config.write_text(json.dumps({'plugins': {'graphify': {'enabled': False}}}))
            before, output = os.getcwd(), io.StringIO()
            try:
                os.chdir(cwd)
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
                    main(['--home', str(home), 'graph', 'status', '--folder', str(target)])
            finally:
                os.chdir(before)
            self.assertEqual(exited.exception.code, 0)
            self.assertFalse(json.loads(output.getvalue())['enabled'])
            (home / 'config.json').write_text(json.dumps({'graphify': {
                'enabled': False, 'python': '/nonexistent/graph-python'}}))
            config.write_text(json.dumps({'plugins': {'graphify': {'enabled': True}}}))
            output = io.StringIO()
            try:
                os.chdir(cwd)
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
                    main(['--home', str(home), 'graph', 'status', '--folder', str(target)])
            finally:
                os.chdir(before)
            self.assertEqual(exited.exception.code, 0)
            self.assertTrue(json.loads(output.getvalue())['enabled'])

    def test_plugin_cli_changes_only_project_switch(self):
        from agent_harness.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'profile'
            home.mkdir()
            (home / 'config.json').write_text('{}')
            path = root / '.trypulacion' / 'config.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'roles': {'worker': {'model': 'glm-4.7'}}}))
            before = os.getcwd()
            try:
                os.chdir(root)
                with contextlib.redirect_stdout(io.StringIO()):
                    main(['--home', str(home), 'plugins', 'disable', 'ponytail', '--project'])
            finally:
                os.chdir(before)
            self.assertEqual(json.loads(path.read_text()), {'roles': {'worker': {'model': 'glm-4.7'}},
                                                           'plugins': {'ponytail': {'enabled': False}}})

    def test_disabled_lookup_returns_none(self):
        from agent_harness.plugins import plugin
        self.assertIsNone(plugin('ponytail', Config(plugins={'ponytail': {'enabled': False}})))

    def test_disabled_graph_lookup_does_not_import_graph(self):
        code = ("import sys; from agent_harness.config import Config; "
                "from agent_harness.plugins import plugin; "
                "plugin('graphify', Config(plugins={'graphify': {'enabled': False}})); "
                "print('agent_harness.graph' in sys.modules)")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent)}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(result.stdout.strip(), 'False')

    def test_enabled_graph_lookup_exposes_graph_storage(self):
        from agent_harness.plugins import plugin
        graphify = plugin('graphify', Config(graphify={'enabled': True}))
        from agent_harness.graph import GraphStore
        self.assertIs(graphify.graph.GraphStore, GraphStore)

    def test_disabled_graph_install_detection_does_not_import_plugin(self):
        code = ("import sys; from agent_harness.config import Config; "
                "from agent_harness.plugins import installed; "
                "print(installed('graphify', {'enabled': False, 'python': '/nonexistent/graph-python'}, Config())); "
                "print('agent_harness.plugins.graphify' in sys.modules)")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent)}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(result.stdout.splitlines(), ['False', 'False'])

    def test_disabled_graph_stays_unloaded_for_start_review_and_doctor(self):
        code = r'''
import contextlib, io, json, os, subprocess, sys, types
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from agent_harness import cli, interactive, worker as worker_module
from agent_harness.context import ContextStore
from agent_harness.engine import Engine
from agent_harness.folder import Folder, REF_PREFIX, repository_identity
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.graphify = {'enabled': True}
cfg.plugins = {'graphify': {'enabled': False}}
cfg.scratch_dir = str(root / 'scratch')
home = root / 'profile'
home.mkdir()
cfg.save(home / 'config.json')
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(home / '.runtime')
workers = WorkerCalls(cfg, store, home)
engine = Engine.__new__(Engine)
engine.cfg = cfg
assert workers.graph_store() is None
assert engine.graph_store() is None
real_subprocess = worker_module.subprocess
runner = types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(pid=4242),
                               run=real_subprocess.run, DEVNULL=real_subprocess.DEVNULL,
                               STDOUT=real_subprocess.STDOUT)
stage = {'title': 'Test', 'task': 'Inspect', 'acceptance': 'Inspected', 'skills': []}
with mock.patch.object(worker_module, 'subprocess', runner):
    result = workers.start(repo, stage, mode='superpowers')
    assert result['status'] == 'started', result
    directory, spec, _ = workers.read(result['call_id'])
    assert 'graph' not in spec and 'graph_query' not in spec['tools']
    after = Folder(repo).snapshot(f"{REF_PREFIX}/{result['call_id']}/after", 'after',
                                  workers.scratch(result['call_id']), since=spec['base'])
    workers.write_status(directory, state='finished', after=after, report='{}', complete=True)
    approved = root / 'approved.md'
    approved.write_text('Approved specification')
    review = workers.review(result['call_id'], approved)
    assert review['status'] == 'started', review
    _, review_spec, _ = workers.read(review['call_id'])
    assert 'graph' not in review_spec and 'graph_query' not in review_spec['tools']
folder = Folder(repo)
head = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], check=True,
                      capture_output=True, text=True, timeout=30).stdout.strip()
contexts = ContextStore(store)
contexts.open_session({'host': 'claude', 'host_session_id': 'test-session',
                       'repository_id': repository_identity(folder), 'worktree': str(repo),
                       'branch': 'main', 'head': head})
accept_out = io.StringIO()
with contextlib.redirect_stdout(accept_out):
    accepted = interactive.accept_command(types.SimpleNamespace(stage='test:1', commit=None,
                                                                  review=None), cfg, home, store, workers)
assert accepted == 0 and 'task_id' not in json.loads(accept_out.getvalue())
status_out = io.StringIO()
with contextlib.redirect_stdout(status_out):
    try:
        cli.main(['--home', str(home), 'graph', 'status', '--folder', str(repo)])
    except SystemExit as exc:
        assert exc.code == 0, exc.code
assert json.loads(status_out.getvalue())['enabled'] is False
assert 'agent_harness.plugins.graphify' not in sys.modules
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try:
        cli.main(['--home', str(home), 'doctor'])
    except (SystemExit, ValueError):
        pass
assert json.loads(out.getvalue())['plugins']['graphify'] == 'off'
assert 'agent_harness.plugins.graphify' not in sys.modules
assert 'agent_harness.graph' not in sys.modules
store.db.close()
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_ocr_and_rtk_live_behind_the_lookup(self):
        import sys
        from agent_harness.plugins import REGISTRY, plugin
        self.assertEqual(REGISTRY['ocr'].module, 'plugins.ocr')
        self.assertEqual(REGISTRY['rtk'].module, 'plugins.rtk')
        ocr = plugin('ocr', Config(plugins={'ocr': {'enabled': True}}))
        self.assertEqual(ocr.__name__, 'agent_harness.plugins.ocr')
        self.assertEqual(ocr.reviewers.__name__, 'agent_harness.plugins.ocr.reviewers')
        rtk = plugin('rtk', Config())
        self.assertEqual(rtk.__name__, 'agent_harness.plugins.rtk')
        from agent_harness import output_filters
        self.assertIs(output_filters, sys.modules['agent_harness.plugins.rtk.output_filters'])

    def test_disabled_ocr_and_rtk_lookups_return_none(self):
        from agent_harness.plugins import plugin
        self.assertIsNone(plugin('ocr', Config()))
        self.assertIsNone(plugin('rtk', Config(plugins={'rtk': {'enabled': False}})))

    def test_disabled_ocr_and_rtk_stay_unloaded_for_start_review_and_doctor(self):
        code = r'''
import contextlib, io, json, subprocess, sys, types
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from agent_harness import cli, worker as worker_module
from agent_harness.folder import Folder, REF_PREFIX
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.scratch_dir = str(root / 'scratch')
cfg.plugins = {'ocr': {'enabled': False}, 'rtk': {'enabled': False}}
home = root / 'profile'
home.mkdir()
cfg.save(home / 'config.json')
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(home / '.runtime')
workers = WorkerCalls(cfg, store, home)
real_subprocess = worker_module.subprocess
runner = types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(pid=4242),
                               run=real_subprocess.run, DEVNULL=real_subprocess.DEVNULL,
                               STDOUT=real_subprocess.STDOUT)
stage = {'title': 'Test', 'task': 'Inspect', 'acceptance': 'Inspected', 'skills': []}
with mock.patch.object(worker_module, 'subprocess', runner):
    result = workers.start(repo, stage, mode='superpowers')
    assert result['status'] == 'started', result
    directory, spec, _ = workers.read(result['call_id'])
    assert 'rtk' not in spec['plugins']
    after = Folder(repo).snapshot(f"{REF_PREFIX}/{result['call_id']}/after", 'after',
                                  workers.scratch(result['call_id']), since=spec['base'])
    workers.write_status(directory, state='finished', after=after, report='{}', complete=True)
    approved = root / 'approved.md'
    approved.write_text('Approved specification')
    try:
        workers.review(result['call_id'], approved, backend='ocr')
        raise AssertionError('the explicit OCR review was not refused')
    except ValueError as exc:
        assert 'ocr is disabled' in str(exc), exc
    review = workers.review(result['call_id'], approved)
    assert review['status'] == 'started', review
    _, review_spec, _ = workers.read(review['call_id'])
    assert review_spec.get('review_backend') != 'ocr'
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try:
        cli.main(['--home', str(home), 'doctor'])
    except (SystemExit, ValueError):
        pass
assert json.loads(out.getvalue())['plugins']['rtk'] == 'off'
assert json.loads(out.getvalue())['plugins']['ocr'] == 'off'
for name in ('agent_harness.plugins.ocr', 'agent_harness.plugins.rtk',
             'agent_harness.output_filters'):
    assert name not in sys.modules, name
store.db.close()
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pi_memory_and_bundle_plugins_live_behind_the_lookup(self):
        from pathlib import Path
        from agent_harness.plugins import REGISTRY, plugin
        for name in ('pi_memory', 'superpowers', 'ponytail', 'ecc'):
            self.assertEqual(REGISTRY[name].module, f'plugins.{name}', name)
        memory = plugin('pi_memory', Config(integration_mode='superpowers'))
        self.assertEqual(memory.__name__, 'agent_harness.plugins.pi_memory')
        self.assertTrue(memory.PI_MEMORY_BUNDLE_FILES)
        guard = Path(memory.__file__).parent / 'resources' / 'pi_memory_guard.ts'
        self.assertTrue(guard.is_file(), 'the memory guard template moves with the plugin')
        for name in ('superpowers', 'ponytail', 'ecc'):
            module = plugin(name, Config(integration_mode='superpowers'))
            self.assertEqual(module.__name__, f'agent_harness.plugins.{name}', name)

    def test_disabled_pi_memory_and_superpowers_stay_unloaded_for_start_review_and_doctor(self):
        code = r'''
import contextlib, io, json, subprocess, sys, types
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from agent_harness import cli, worker as worker_module
from agent_harness.folder import Folder, REF_PREFIX
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.scratch_dir = str(root / 'scratch')
cfg.plugins = {'pi_memory': {'enabled': False}, 'superpowers': {'enabled': False}}
home = root / 'profile'
home.mkdir()
cfg.save(home / 'config.json')
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(home / '.runtime')
workers = WorkerCalls(cfg, store, home)
real_subprocess = worker_module.subprocess
runner = types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(pid=4242),
                               run=real_subprocess.run, DEVNULL=real_subprocess.DEVNULL,
                               STDOUT=real_subprocess.STDOUT)
stage = {'title': 'Test', 'task': 'Inspect', 'acceptance': 'Inspected', 'skills': []}
with mock.patch.object(worker_module, 'subprocess', runner):
    result = workers.start(repo, stage, mode='superpowers')
    assert result['status'] == 'started', result
    directory, spec, _ = workers.read(result['call_id'])
    assert 'pi_memory' not in spec['plugins'] and 'superpowers' not in spec['plugins'], spec['plugins']
    assert 'remember' not in spec['tools'] and 'recall' not in spec['tools'], spec['tools']
    assert not any('pi-memory/' in path for path in spec['integrations']['hashes'])
    refused = workers.start(repo, {'title': 'T', 'task': 'I', 'acceptance': 'A',
                                   'skills': ['superpowers:test-driven-development']},
                            mode='superpowers')
    assert refused['status'] == 'needs_setup', refused
    assert 'superpowers:test-driven-development' in refused['reason'], refused
    refused_tools = workers.start(repo, {'title': 'T', 'task': 'I', 'acceptance': 'A', 'skills': []},
                                  tools=['read', 'remember'], mode='superpowers')
    assert refused_tools['status'] == 'needs_setup', refused_tools
    assert 'pi_memory plugin' in refused_tools['reason'], refused_tools
    after = Folder(repo).snapshot(f"{REF_PREFIX}/{result['call_id']}/after", 'after',
                                  workers.scratch(result['call_id']), since=spec['base'])
    workers.write_status(directory, state='finished', after=after, report='{}', complete=True)
    approved = root / 'approved.md'
    approved.write_text('Approved specification')
    review = workers.review(result['call_id'], approved)
    assert review['status'] == 'started', review
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try:
        cli.main(['--home', str(home), 'doctor'])
    except (SystemExit, ValueError):
        pass
report = json.loads(out.getvalue())
assert report['plugins']['pi_memory'] == 'off', report['plugins']
assert report['plugins']['superpowers'] == 'off', report['plugins']
for name in ('agent_harness.plugins.pi_memory', 'agent_harness.plugins.superpowers'):
    assert name not in sys.modules, name
store.db.close()
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_recorded_filter_manifest_keeps_launching_with_rtk_disabled(self):
        # The review's path 1: a call recorded while rtk was on keeps its
        # recorded manifest (worker resume / report repair pass it verbatim);
        # turning the plugin off afterwards must not drop the leaf's scratch
        # variable — the recorded call keeps its recorded behaviour.
        code = r'''
import json, os, sys, types
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from tests.test_report_recovery import ScriptedPi, report_text
from agent_harness import worker as worker_module
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.scratch_dir = str(root / 'scratch')
bin_dir = root / 'bin'
bin_dir.mkdir()
fake_rtk = bin_dir / 'rtk'
fake_rtk.write_text('#!/bin/sh\ncase "$1" in --version) echo "rtk 1.1.0";; esac\n')
fake_rtk.chmod(0o755)
import subprocess
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(root / 'runtime')
workers = WorkerCalls(cfg, store, root / 'home')
stage = {'title': 'T', 'task': 'I', 'acceptance': 'A', 'skills': []}
with mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(fake_rtk),
                                  'AGENT_MANAGER_RTK_PROBE': 'pass'}):
    manifest = workers.integrations.prepare(repo, repo, 'implement', [], ['read'], [str(memory)])
assert manifest['worker_output_filter']['enabled'] is True, manifest['worker_output_filter']
# The profile disables the plugin AFTER the call was recorded; a fresh
# controller process (no plugin module loaded) resumes the recorded manifest.
cfg.plugins = {'rtk': {'enabled': False}}
for name in [n for n in list(sys.modules)
             if n == 'agent_harness.plugins.rtk' or n.startswith('agent_harness.plugins.rtk.')
             or n == 'agent_harness.output_filters']:
    del sys.modules[name]
environments = []
class Recording(ScriptedPi):
    def __call__(self, cmd, **kwargs):
        if self.scripted_launch(cmd) and cmd[0] != sys.executable:
            environments.append(dict(kwargs.get('env') or {}))
        return super().__call__(cmd, **kwargs)
pi = Recording([{'text': report_text()}])
with mock.patch.object(worker_module.subprocess, 'Popen', side_effect=pi):
    result = workers.start(repo, stage, tools=['read'], mode='superpowers',
                           integration_manifest=json.loads(json.dumps(manifest)))
    assert result['status'] == 'started', result
    workers.run(result['call_id'])
assert environments, 'the worker was never launched'
env = environments[0]
assert env['AGENT_MANAGER_RTK_SCRATCH'] == str(workers.scratch(result['call_id'])), \
    sorted(key for key in env if key.startswith('AGENT_MANAGER_RTK'))
assert env['AGENT_MANAGER_RTK_HELPER'] == (manifest.get('environment') or {})['AGENT_MANAGER_RTK_HELPER']
assert 'agent_harness.plugins.rtk' not in sys.modules
assert 'agent_harness.output_filters' not in sys.modules
store.db.close()
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_project_enabled_rtk_filter_launches_with_the_scratch_variable(self):
        # The review's path 2: rtk off globally but on in the project file — a
        # fresh call's manifest enables the filter (prepare resolves with the
        # repository), so the launch must carry the leaf's scratch variable.
        code = r'''
import os, sys
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from tests.test_report_recovery import ScriptedPi, report_text
from agent_harness import worker as worker_module
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.scratch_dir = str(root / 'scratch')
cfg.plugins = {'rtk': {'enabled': False}}
project = repo / '.trypulacion' / 'config.json'
project.parent.mkdir()
project.write_text('{"plugins": {"rtk": {"enabled": true}}}')
bin_dir = root / 'bin'
bin_dir.mkdir()
fake_rtk = bin_dir / 'rtk'
fake_rtk.write_text('#!/bin/sh\ncase "$1" in --version) echo "rtk 1.1.0";; esac\n')
fake_rtk.chmod(0o755)
import subprocess
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(root / 'runtime')
workers = WorkerCalls(cfg, store, root / 'home')
stage = {'title': 'T', 'task': 'I', 'acceptance': 'A', 'skills': []}
environments = []
class Recording(ScriptedPi):
    def __call__(self, cmd, **kwargs):
        if self.scripted_launch(cmd) and cmd[0] != sys.executable:
            environments.append(dict(kwargs.get('env') or {}))
        return super().__call__(cmd, **kwargs)
pi = Recording([{'text': report_text()}])
with mock.patch.object(worker_module.subprocess, 'Popen', side_effect=pi), \
        mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(fake_rtk),
                                     'AGENT_MANAGER_RTK_PROBE': 'pass'}):
    result = workers.start(repo, stage, tools=['read'], mode='superpowers')
    assert result['status'] == 'started', result
    _, spec, _ = workers.read(result['call_id'])
    assert 'rtk' in spec['plugins'], spec['plugins']
    assert spec['integrations']['worker_output_filter']['enabled'] is True
    workers.run(result['call_id'])
assert environments, 'the worker was never launched'
env = environments[0]
assert env['AGENT_MANAGER_RTK_SCRATCH'] == str(workers.scratch(result['call_id'])), \
    sorted(key for key in env if key.startswith('AGENT_MANAGER_RTK'))
store.db.close()
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_graph_install_detection_uses_configured_interpreter(self):
        from agent_harness.plugins import installed
        with mock.patch('agent_harness.graph_adapter.GraphifyAdapter') as adapter:
            adapter.return_value.version.return_value = '0.9.97'
            self.assertTrue(installed('graphify', {'python': '/tmp/graph-python'}, Config()))
            adapter.assert_called_once_with('/tmp/graph-python')

    def test_incomplete_memory_source_is_reported_missing(self):
        from agent_harness.plugins import installed
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(installed('pi_memory', {'source': tmp}, Config(memory_dir=tmp)))

    def test_host_plugin_detected_from_host_settings(self):
        from agent_harness.plugins import installed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'settings.json').write_text(json.dumps({'enabledPlugins': {
                'context-mode@example': True, 'claude-mem@example': True}}))
            with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': tmp, 'CODEX_HOME': tmp}), \
                    mock.patch('pathlib.Path.cwd', return_value=root):
                self.assertTrue(installed('context_mode', {}, Config()))
                self.assertTrue(installed('claude_mem', {}, Config()))

    def test_disabling_claude_mem_avoids_its_maintenance_adapter(self):
        from agent_harness import maintenance
        cfg = Config(plugins={'claude_mem': {'enabled': False}})
        with mock.patch.object(maintenance, 'ClaudeMemAdapter') as adapter:
            backend = maintenance.default_adapter(cfg)
        self.assertIsInstance(backend, maintenance.UnavailableMemoryAdapter)
        adapter.assert_not_called()

    def test_project_disables_maintenance_memory_adapter(self):
        from agent_harness import maintenance
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / '.trypulacion' / 'config.json'
            config.parent.mkdir()
            config.write_text(json.dumps({'plugins': {'claude_mem': {'enabled': False}}}))
            queue = maintenance.MaintenanceQueue.__new__(maintenance.MaintenanceQueue)
            queue.cfg = Config()
            queue.adapter = mock.Mock()
            queue.adapter.name = 'claude-mem'
            self.assertIsInstance(queue._adapter_for({'worktree': str(root)}), maintenance.UnavailableMemoryAdapter)

    def test_project_can_reenable_maintenance_memory_adapter(self):
        from agent_harness import maintenance
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / '.trypulacion' / 'config.json'
            config.parent.mkdir()
            config.write_text(json.dumps({'plugins': {'claude_mem': {'enabled': True}}}))
            queue = maintenance.MaintenanceQueue.__new__(maintenance.MaintenanceQueue)
            queue.cfg = Config(plugins={'claude_mem': {'enabled': False}})
            queue.adapter = maintenance.UnavailableMemoryAdapter()
            with mock.patch.object(maintenance, 'ClaudeMemAdapter') as factory:
                factory.return_value.health.return_value = {'status': 'ok'}
                self.assertIs(queue._adapter_for({'worktree': str(root)}), factory.return_value)

    def test_disabled_claude_mem_is_not_used_in_state_references(self):
        from agent_harness import restore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / '.trypulacion' / 'config.json'
            config.parent.mkdir()
            config.write_text(json.dumps({'plugins': {'claude_mem': {'enabled': False}}}))
            with mock.patch.object(restore.memory, 'claude_mem_refs') as refs:
                restore.memory_refs(root, cfg=Config())
            refs.assert_not_called()

    def test_missing_maintenance_plugins_do_not_block_pi(self):
        from agent_harness import maintenance
        cfg = Config(integration_mode='superpowers')
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(maintenance.shutil, 'which', return_value=None):
            plan = maintenance.maintenance_launch_plan(cfg, Path(tmp))
        self.assertNotIn('ponytail source', plan['missing'])
        self.assertNotIn('pi_memory source', plan['missing'])

    def test_maintenance_argv_omits_missing_optional_extensions(self):
        from agent_harness.providers import pi_maintenance_argv
        plan = {'node': '/node', 'pi': '/pi', 'maintenance_extension': '/bridge',
                'ponytail_extension': None, 'pi_memory_extension': None}
        argv = pi_maintenance_argv(plan, '/tmp/session')
        self.assertEqual(argv.count('-e'), 1)
        self.assertNotIn(None, argv)

    def test_maintenance_bundle_honors_project_switches(self):
        from agent_harness.integrations import Integrations
        from tests.test_integrations import integration_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, repo, _, _ = integration_fixture(root)
            pony = Path(cfg.integration_sources['ponytail'])
            (pony / 'hooks').mkdir()
            for name in ('ponytail-config.js', 'ponytail-instructions.js'):
                (pony / 'hooks' / name).write_text('fixture')
            config = repo / '.trypulacion' / 'config.json'
            config.parent.mkdir()
            config.write_text(json.dumps({'plugins': {'pi_memory': {'enabled': False},
                                                     'ponytail': {'enabled': False}}}))
            result = Integrations(cfg, root / 'runtime').maintenance_bundle(repo)
            self.assertFalse(result['pi_memory'])
            self.assertFalse(result['ponytail'])

    def test_global_plugin_settings_override_old_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'integration_sources': {'ecc': '/tmp/old'},
                                        'plugins': {'ecc': {'source': '/tmp/new'},
                                                    'ocr': {'model': 'glm-4.7'}}}))
            cfg = Config.load(path)
            self.assertEqual(cfg.integration_sources['ecc'], '/tmp/new')
            self.assertEqual(cfg.ocr_model, 'glm-4.7')

    def test_project_can_disable_ocr_reviewer(self):
        from agent_harness.config import effective_roles, review_backend_of
        from tests.profile_fixtures import LegacyConfig
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / '.trypulacion' / 'config.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'plugins': {'ocr': {'enabled': False}}}))
            # An explicit profile: the bare Config names no worker, so the
            # resolver would fall back to PATH detection.
            cfg = LegacyConfig(review_backend='ocr')
            self.assertEqual(review_backend_of(cfg, root), 'pi')
            self.assertEqual(effective_roles(cfg, project_root=root)['reviewer']['runtime'], 'pi')

    def test_enabling_ocr_does_not_select_it_for_reviewer(self):
        from agent_harness.config import effective_roles, review_backend_of
        from tests.profile_fixtures import LegacyConfig
        cfg = LegacyConfig(plugins={'ocr': {'enabled': True}})
        self.assertEqual(effective_roles(cfg)['reviewer']['runtime'], 'pi')
        self.assertEqual(review_backend_of(cfg), 'pi')

    def test_disabled_ocr_does_not_give_its_identity_to_pi(self):
        from agent_harness.config import effective_roles
        from tests.profile_fixtures import LegacyConfig
        cfg = LegacyConfig(roles={'reviewer': {'runtime': 'ocr', 'model': 'other-model', 'effort': 'low'}},
                           plugins={'ocr': {'enabled': False}})
        reviewer = effective_roles(cfg)['reviewer']
        self.assertEqual((reviewer['runtime'], reviewer['model'], reviewer['effort']), ('pi', 'glm-5.3', 'max'))

    def test_project_can_disable_manager_graph_context(self):
        from agent_harness.engine import Engine
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / '.trypulacion' / 'config.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'plugins': {'graphify': {'enabled': False}}}))
            engine = Engine.__new__(Engine)
            engine.cfg = Config(graphify={'enabled': True})
            engine.graph_store = mock.Mock(return_value=None)
            self.assertIsNone(engine.prepare_graph({'folder': str(root), 'repository': str(root)}))
            engine.graph_store.assert_not_called()

    def test_graph_status_uses_project_switch(self):
        from agent_harness.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'profile'
            home.mkdir()
            (home / 'config.json').write_text(json.dumps({'graphify': {'enabled': True}}))
            path = root / '.trypulacion' / 'config.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'plugins': {'graphify': {'enabled': False}}}))
            output = io.StringIO()
            before = os.getcwd()
            try:
                os.chdir(root)
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
                    main(['--home', str(home), 'graph', 'status'])
            finally:
                os.chdir(before)
            self.assertEqual(exited.exception.code, 0)
            self.assertFalse(json.loads(output.getvalue())['enabled'])

    def test_old_keys_and_project_switch_merge(self):
        from agent_harness.plugins import resolve_plugins
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / '.trypulacion' / 'config.json'
            project.parent.mkdir()
            project.write_text(json.dumps({'plugins': {'ponytail': {'enabled': False}}}))
            cfg = Config(integration_mode='superpowers', integration_sources={'ponytail': '/tmp/pony'},
                         plugins={'ecc': {'enabled': False}})
            plugins = resolve_plugins(cfg, root)
            self.assertEqual(plugins['ponytail'], {'enabled': False, 'source': '/tmp/pony'})
            self.assertFalse(plugins['ecc']['enabled'])
            self.assertTrue(plugins['superpowers']['enabled'])

    def test_project_rejects_plugin_source(self):
        from agent_harness.plugins import resolve_plugins
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / '.trypulacion' / 'config.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'plugins': {'ponytail': {'source': '/tmp/x'}}}))
            with self.assertRaises(ValueError):
                resolve_plugins(Config(), root)


#: Item 6d: the compatibility aliases that still have referents stay (the
#: pinned graph bundle carries the graph trio as bytes, the helper imports
#: ``agent_harness.graph_query``, tests and the manager guidance name
#: ``agent_harness/output_filters.py``); ``agent_harness/reviewers.py`` had
#: no referent outside two test-internal patch targets and is gone.
KEPT_SHIMS = ("graph.py", "graph_adapter.py", "graph_query.py", "output_filters.py")
#: The same shims as absolute module names (what the aliases export).
SHIM_MODULES = frozenset(f"agent_harness.{name[:-3]}" for name in KEPT_SHIMS) | {"agent_harness.reviewers"}
#: The lookup surface ``from .plugins import ...`` may legally name.
LOOKUP_SURFACE = frozenset({"plugin", "resolve_plugins", "REGISTRY", "Descriptor",
                            "check_plugins", "installed", "_ALL", "_OCR_KEYS",
                            "MEMORY_FILES", "plugins"})
HARNESS_PLUGINS = ("superpowers", "ponytail", "ecc", "pi_memory", "graphify", "ocr", "rtk")
#: Every plugin switch the all-off test turns off (the harness plugins plus
#: the two host ones, whose module is manager_profile itself).
ALL_DISABLED_PLUGINS = (*HARNESS_PLUGINS, "claude_mem", "context_mode")


def core_module_paths():
    """Every core module the 6d guard covers: ``agent_harness/*.py`` and
    ``agent_harness/runtimes/*.py`` — everything outside ``agent_harness/plugins/``
    except the compatibility shims themselves."""
    package = Path(agent_harness.__file__).resolve().parent
    paths = [path for path in sorted(package.glob("*.py")) if path.name not in KEPT_SHIMS]
    paths += sorted((package / "runtimes").glob("*.py"))
    return paths


class PluginBoundaryGuardTests(unittest.TestCase):
    """Item 6d guard 1: core reaches plugin code only through the lookup."""

    def absolute_target(self, path, module, level, name=None):
        """One import target resolved to its absolute module name for `path`.

        Relative imports are resolved against the file's package first
        (review finding 3: ``from ..plugins import X`` in runtimes/*.py and
        ``from .. import graph`` are the same edges as their level-1 forms
        in agent_harness/*.py), so every form of an import is matched by its
        absolute name."""
        if not level:
            # `from agent_harness import graph` names the submodule, not the package.
            return f"{module}.{name}" if module == "agent_harness" and name else module
        package = "agent_harness.runtimes" if path.parent.name == "runtimes" else "agent_harness"
        parts = package.split(".")
        if level > 1:
            parts = parts[:len(parts) - (level - 1)]
        base = ".".join(parts)
        if module:
            return f"{base}.{module}"
        return f"{base}.{name}" if name else base

    def import_violations(self, path):
        """Direct plugin imports in one core module (import statements only).

        Both ``from .plugins.<name>`` and the old alias paths
        (``agent_harness.graph`` and friends) bypass the lookup: importing
        either loads the plugin unconditionally. ``from .plugins import
        plugin`` names the lookup itself and is the allowed pattern. Every
        import is matched by its absolute module name (level-1 and level-2
        relative forms included)."""
        violations = []
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    full = self.absolute_target(path, alias.name, 0)
                    if full.startswith("agent_harness.plugins.") or full in SHIM_MODULES:
                        violations.append((node.lineno, f"import {full}"))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    full = self.absolute_target(path, node.module, node.level, alias.name)
                    if full == "agent_harness.plugins":
                        if alias.name not in LOOKUP_SURFACE:
                            violations.append((node.lineno, f"from {full} import {alias.name}"))
                    elif full.startswith("agent_harness.plugins.") or full in SHIM_MODULES:
                        violations.append((node.lineno, f"import {full} (from-import)"))
        return violations

    def test_package_from_import_of_a_shim_is_a_violation(self):
        # `from agent_harness import graph` loads the plugin like `from .graph import X`.
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.py"
            probe.write_text("from agent_harness import graph\n")
            self.assertTrue(self.import_violations(probe))

    def test_no_core_module_imports_a_plugin_directly(self):
        for path in core_module_paths():
            for lineno, what in self.import_violations(path):
                self.fail(f"{path.relative_to(ROOT)}:{lineno}: core imports a plugin module "
                          f"directly ({what}); reach it through plugins.plugin()")

    def importlib_plugin_loads(self, path):
        """Every import_module call in one core module whose argument names
        the plugins package in any form (review finding 3: the relative
        ``import_module('.plugins.ocr', __package__)`` spelling included)."""
        sites = []
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            called = function.attr if isinstance(function, ast.Attribute) else \
                (function.id if isinstance(function, ast.Name) else None)
            if called != "import_module" or not node.args:
                continue
            constants = [part.value for part in ast.walk(node.args[0])
                         if isinstance(part, ast.Constant) and isinstance(part.value, str)]
            if any("plugins" in value for value in constants):
                sites.append((node.lineno, " ".join(constants)))
        return sites

    def test_plugin_importlib_fallbacks_stay_commented(self):
        # The two deliberately kept importlib fallbacks (recorded/legacy
        # manifests: the maintenance bundle's legacy sources, the recorded
        # superpowers manifest) are allowed only while their reason stays
        # written beside them — an uncommented one, in any spelling, is a
        # silent direct import.
        package = Path(agent_harness.__file__).resolve().parent
        integrations = package / "integrations.py"
        lines = integrations.read_text(encoding="utf-8").splitlines()
        sites = [lineno for lineno, _ in self.importlib_plugin_loads(integrations)]
        self.assertEqual(len(sites), 2, sites)
        for lineno in sites:
            context = lines[max(0, lineno - 7):lineno - 1]
            self.assertTrue(any(line.strip().startswith("#") for line in context),
                            f"uncommented plugin importlib fallback at line {lineno}")
        for path in core_module_paths():
            if path.name == "integrations.py":
                continue
            self.assertEqual(self.importlib_plugin_loads(path), [], path)

    def test_graphify_loads_only_through_the_bridge(self):
        # Review finding 1: engine/worker/maintenance graph_store guards used
        # the lookup only for its import side effect (the bridge proxies
        # resolve through sys.modules). The bridge's ensure is the one
        # loader; no other core module calls plugin("graphify", ...).
        for path in core_module_paths():
            if path.name == "graph_bridge.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                function = node.func
                called = function.attr if isinstance(function, ast.Attribute) else \
                    (function.id if isinstance(function, ast.Name) else None)
                first = node.args[0]
                if called == "plugin" and isinstance(first, ast.Constant) and first.value == "graphify":
                    self.fail(f"{path.relative_to(ROOT)}:{node.lineno}: loads graphify through "
                              f"the lookup instead of graph_bridge.ensure")

    def test_no_discarded_plugin_load_calls_in_core(self):
        # 6b OCR review carry-over: `plugin("graphify", ...)` / bridge
        # `_backend(...)` calls whose result is discarded are load-bearing
        # side effects (the bridge proxies resolve through sys.modules). The
        # dependency is explicit now: every load consumes its result.
        for path in core_module_paths():
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                    continue
                function = node.value.func
                name = function.attr if isinstance(function, ast.Attribute) else \
                    (function.id if isinstance(function, ast.Name) else None)
                if name in ("plugin", "_backend", "ensure"):
                    self.fail(f"{path.relative_to(ROOT)}:{node.lineno}: discarded "
                              f"{name}(...) call kept only for its import side effect")

    def test_unused_alias_shims_are_removed(self):
        package = Path(agent_harness.__file__).resolve().parent
        self.assertFalse((package / "reviewers.py").exists(),
                         "agent_harness/reviewers.py: nothing outside two test patch "
                         "targets imported it; the OCR plugin is reached through the lookup")
        from agent_harness import graph, graph_adapter, graph_query, output_filters
        from agent_harness.plugins import plugin
        graphify = plugin('graphify', Config(graphify={'enabled': True}))
        self.assertIs(graph, graphify.graph)
        self.assertIs(graph_adapter, graphify.adapter)
        self.assertIs(graph_query, graphify.query)
        rtk = plugin('rtk', Config())
        self.assertIs(output_filters, rtk.output_filters)

    def test_core_paths_work_with_every_plugin_disabled(self):
        # 6d guard 2: a temporary profile and project file turn every plugin
        # off; the core paths (worker start with a patched Popen, review with
        # the non-OCR reviewer, doctor, plugins list, config show) all work
        # and no agent_harness.plugins.<name> package is ever imported.
        code = r'''
import contextlib, io, json, subprocess, sys, types
from pathlib import Path
from unittest import mock
from tests.test_integrations import integration_fixture
from agent_harness import cli, worker as worker_module
from agent_harness.folder import Folder, REF_PREFIX
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

root = Path.cwd()
cfg, repo, memory, _ = integration_fixture(root)
cfg.scratch_dir = str(root / 'scratch')
off = {name: {'enabled': False} for name in __ALL_DISABLED_PLUGINS__}
cfg.plugins = dict(off)
home = root / 'profile'
home.mkdir()
cfg.save(home / 'config.json')
project = repo / '.trypulacion' / 'config.json'
project.parent.mkdir()
project.write_text(json.dumps({'plugins': dict(off)}))
for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Test'),
             ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
             ('commit', '-qm', 'initial')):
    subprocess.run(['git', '-C', str(repo), *args], check=True, timeout=30)
store = Store(home / '.runtime')
workers = WorkerCalls(cfg, store, home)
real_subprocess = worker_module.subprocess
runner = types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(pid=4242),
                               run=real_subprocess.run, DEVNULL=real_subprocess.DEVNULL,
                               STDOUT=real_subprocess.STDOUT)
stage = {'title': 'Test', 'task': 'Inspect', 'acceptance': 'Inspected', 'skills': []}
with mock.patch.object(worker_module, 'subprocess', runner):
    result = workers.start(repo, stage, mode='superpowers')
    assert result['status'] == 'started', result
    directory, spec, _ = workers.read(result['call_id'])
    assert spec['plugins'] == [], spec['plugins']
    assert 'graph' not in spec and 'graph_query' not in spec['tools']
    after = Folder(repo).snapshot(f"{REF_PREFIX}/{result['call_id']}/after", 'after',
                                  workers.scratch(result['call_id']), since=spec['base'])
    workers.write_status(directory, state='finished', after=after, report='{}', complete=True)
    approved = root / 'approved.md'
    approved.write_text('Approved specification')
    review = workers.review(result['call_id'], approved)
    assert review['status'] == 'started', review
    _, review_spec, _ = workers.read(review['call_id'])
    assert review_spec.get('review_backend') != 'ocr'
for argv in (['doctor'], ['plugins', 'list'], ['config', 'show', '--folder', str(repo)]):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            cli.main(['--home', str(home), *argv])
        except (SystemExit, ValueError):
            pass
    document = json.loads(out.getvalue())
    if argv[0] == 'doctor':
        assert all(state == 'off' for name, state in document['plugins'].items()), document['plugins']
    elif argv[0] == 'plugins':
        assert all(not settings['enabled'] for settings in document.values()), document
    else:
        assert document['project_config'] == str(project), document['project_config']
        assert 'roles' in document and 'plugins' not in document
for name in __HARNESS_PLUGIN_MODULES__:
    assert name not in sys.modules, name
store.db.close()
'''  # the plugin name lists come from the module constants (review finding 4)
        code = (code.replace("__ALL_DISABLED_PLUGINS__", repr(ALL_DISABLED_PLUGINS))
                .replace("__HARNESS_PLUGIN_MODULES__",
                         repr(tuple(f"agent_harness.plugins.{name}" for name in HARNESS_PLUGINS))))
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                   'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)


class ImportCycleGuardTests(unittest.TestCase):
    """Item 6d: the context/memory/restore/context_policy/manager_profile
    import cycles are broken — context is the storage leaf the others build
    on, and every one of the five imports alone in a fresh process."""

    CYCLE_MODULES = ("context", "memory", "restore", "context_policy", "manager_profile")

    def module_level_targets(self, path):
        """The internal modules one file imports at module level (relative
        and absolute forms both — review finding 2: `from agent_harness.memory
        import X` / `import agent_harness.memory` are the same edge as
        `from .memory import X`)."""
        targets = set()
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if parts[0] == "agent_harness" and len(parts) > 1:
                        targets.add(parts[1])
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.module:
                        targets.add(node.module.split(".")[0])
                    else:
                        targets.update(alias.name for alias in node.names)
                elif node.module and node.module.startswith("agent_harness."):
                    targets.add(node.module.split(".")[1])
                elif node.module == "agent_harness":
                    targets.update(alias.name for alias in node.names)
        return targets

    def test_package_from_import_spelling_is_seen(self):
        # `from agent_harness import memory` is the same edge as `from .memory import X`.
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.py"
            probe.write_text("from agent_harness import memory\n")
            self.assertIn("memory", self.module_level_targets(probe))

    def test_context_imports_none_of_the_cycle_modules_at_module_level(self):
        package = Path(agent_harness.__file__).resolve().parent
        targets = self.module_level_targets(package / "context.py")
        for name in self.CYCLE_MODULES:
            self.assertNotIn(name, targets,
                             f"context (the storage leaf) imports {name} at module level; "
                             "move the shared piece into the module that owns it")

    def test_each_cycle_module_imports_alone_in_a_fresh_process(self):
        for name in self.CYCLE_MODULES:
            code = (f"import sys; import agent_harness.{name}; "
                    f"print('agent_harness.{name}' in sys.modules)")
            with tempfile.TemporaryDirectory() as tmp:
                env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
                       'HOME': tmp, 'CODEX_HOME': tmp, 'CLAUDE_CONFIG_DIR': tmp, 'TMPDIR': tmp}
                result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                        capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0,
                             f"agent_harness.{name} does not import alone:\n{result.stderr}")
            self.assertEqual(result.stdout.strip(), 'True')


class GraphifyCarryoverTests(unittest.TestCase):
    """The 6b OCR review carry-overs folded into 6d."""

    def test_graphify_defaults_have_one_source(self):
        from agent_harness import graph_config
        from agent_harness.plugins.graphify import adapter
        self.assertIs(adapter.DEFAULT_GRAPHIFY_PYTHON, graph_config.DEFAULT_GRAPHIFY_PYTHON)
        self.assertIs(adapter.DEFAULT_BUILD_TIMEOUT, graph_config.DEFAULT_BUILD_TIMEOUT)
        self.assertIs(adapter.DEFAULT_QUERY_TIMEOUT, graph_config.DEFAULT_QUERY_TIMEOUT)
        source = (Path(graph_config.__file__).read_text(encoding="utf-8"))
        self.assertEqual(source.count("1500"), 1,
                         "the 1500 query-budget default is written twice")
        self.assertEqual(source.count("12288"), 1,
                         "the 12288 query-bytes default is written twice")
        graph_source = Path(adapter.__file__).read_text(encoding="utf-8")
        for constant in ("DEFAULT_GRAPHIFY_PYTHON =", "DEFAULT_BUILD_TIMEOUT =",
                         "DEFAULT_QUERY_TIMEOUT ="):
            self.assertNotIn(constant, graph_source,
                             f"plugins/graphify/adapter.py still defines {constant.split()[0]}")

    def test_graph_module_carries_no_dead_default_imports(self):
        from agent_harness.plugins.graphify import graph
        source = Path(graph.__file__).read_text(encoding="utf-8")
        for name in ("DEFAULT_GRAPHIFY_PYTHON", "DEFAULT_BUILD_TIMEOUT", "DEFAULT_QUERY_TIMEOUT"):
            self.assertNotIn(name, source,
                             "plugins/graphify/graph.py: dead DEFAULT_* import")

    def test_on_disk_format_constants_have_one_source(self):
        from agent_harness import graph_support, maintenance
        from agent_harness.plugins.graphify import graph
        self.assertIs(graph.STAGE_BINDING_SCHEMA, graph_support.STAGE_BINDING_SCHEMA)
        self.assertIs(maintenance.STAGE_BINDING_SCHEMA, graph_support.STAGE_BINDING_SCHEMA)
        self.assertIs(graph.EXPORTS_DIR_NAME, graph_support.EXPORTS_DIR_NAME)
        self.assertIs(maintenance.EXPORTS_DIR_NAME, graph_support.EXPORTS_DIR_NAME)

    def test_parse_graphify_threads_the_section_name(self):
        from agent_harness.graph_config import GraphConfigError, parse_graphify
        with self.assertRaises(GraphConfigError) as raised:
            parse_graphify({'enabled': True, 'python': 'relative/path'}, name='legacy_graph')
        self.assertIn('legacy_graph.python', str(raised.exception))
        self.assertNotIn('graphify.python', str(raised.exception))
        with self.assertRaises(GraphConfigError) as raised:
            parse_graphify({'enabled': True, 'query_budget_tokens': 4}, name='legacy_graph')
        self.assertIn('legacy_graph.query_budget_tokens must be between', str(raised.exception))

    def test_bridge_ensure_loads_through_the_lookup(self):
        from agent_harness import graph_bridge
        from agent_harness.plugins import plugin
        self.assertTrue(callable(graph_bridge.ensure))
        code = ("import sys; from agent_harness.config import Config; "
                "from agent_harness import graph_bridge; "
                "backend = graph_bridge.ensure(Config(plugins={'graphify': {'enabled': False}})); "
                "print(backend is None, 'agent_harness.plugins.graphify' in sys.modules)")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parent.parent)}
            result = subprocess.run([sys.executable, '-c', code], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(result.stdout.split(), ['True', 'False'])
        graphify = plugin('graphify', Config(graphify={'enabled': True}))
        self.assertIs(graph_bridge.ensure(Config(graphify={'enabled': True})), graphify)
