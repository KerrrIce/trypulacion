import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness.integrations import Integrations
from agent_harness.output_filters import worker_launch_env
from agent_harness.sandbox import seatbelt_profile, pi_protected_paths
from test_integrations import integration_fixture


class PiMemoryRuntimeTests(unittest.TestCase):
    """Exercise actual installed Pi loading; never call an authenticated provider.

    The two Seatbelt tests need the outer host (Seatbelt does not nest inside
    a controller sandbox, AM-010) and skip in-worker with OUTER-HOST-ONLY:
    through tests/host_only.py; the manager runs them outside it."""

    def test_native_extensions_discover_once_with_manager_selected_skills(self):
        pi, node = shutil.which('pi'), shutil.which('node')
        source = (Path.home() / 'Harness/GhClonedTools/pi-memory')
        if not pi or not node or not source.exists() or not Path('/usr/bin/sandbox-exec').exists():
            self.skipTest('Requires supplied Pi/memory and macOS Seatbelt')
        host_only.skip_unless_outer_host(
            self, why='the loader probe runs under a real sandbox-exec profile')
        # The one resolver (both layouts, s5-pi-managed-install): the managed
        # launcher's parents are ~/.pi, not the package.
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            runtime = Path(resolve_pi_package(pi)['package_dir'])
        except PiPackageError as exc:
            self.skipTest(f'Installed Pi is not resolvable: {exc}')
        if not (runtime / 'dist/core/extensions/loader.js').exists():
            self.skipTest('Installed Pi does not expose its extension loader')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg, repo, memory, _ = integration_fixture(root)
            cfg.integration_sources['pi_memory'] = str(source)
            cfg.integration_sources['ponytail'] = str(Path.home() / 'Harness/GhClonedTools/ponytail')
            if not Path(cfg.integration_sources['ponytail'], 'pi-extension/index.js').exists():
                self.skipTest('Requires the supplied native Ponytail extension')
            project = json.loads((repo/'.dev-repo.json').read_text())
            project['worker']['append_system_prompt'] = [str(Path(cfg.integration_sources['ponytail'])/'skills/ponytail/SKILL.md')]
            (repo/'.dev-repo.json').write_text(json.dumps(project))
            manifest = Integrations(cfg, root/'runtime').prepare(repo, repo, 'implement',
                ['ecc:error-handling', 'ponytail:ponytail-review', 'superpowers:verification-before-completion'], ['read'], [memory])
            manifest_file = root/'manifest.json'
            manifest_file.write_text(json.dumps(manifest))
            (repo/'.pi').mkdir()
            (repo/'.pi/settings.json').write_text(json.dumps({'packages':[
                str(source), cfg.integration_sources['ponytail']]}))
            # Stand-in for the configured global MCP adapter; never connect real accounts/servers.
            mcp = root/'mcp-adapter'
            mcp.mkdir()
            (mcp/'package.json').write_text(json.dumps({'type':'module','pi':{'extensions':['index.js']}}))
            (mcp/'index.js').write_text('export default function(pi) { pi.registerTool({name:"mcp",label:"MCP",'
                'description:"Fixture MCP",parameters:{type:"object",properties:{}},'
                'execute:async()=>({content:[{type:"text",text:"fixture MCP result"}]})}); }')
            (root/'pi').mkdir()
            (root/'pi/settings.json').write_text(json.dumps({'packages':[str(mcp)]}))
            env = {**os.environ, **manifest['environment'],
                   **worker_launch_env(manifest, root),
                   'PYTHONDONTWRITEBYTECODE':'1',
                   'PI_CODING_AGENT_DIR':str(root/'pi'), 'PI_OFFLINE':'1', 'JITI_FS_CACHE':'false', 'TMPDIR':str(root)}
            seeded = subprocess.run([manifest['environment']['PI_MEMORY_CLI'], 'graduate', '--id', 'm01',
                                     '--text', 'TEST MEMORY CONTEXT', '--json'],
                                    capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(seeded.returncode, 0, seeded.stderr)
            probe = Path(__file__).parent/'fixtures/pi_native_probe.mjs'
            nested = repo/'src'
            nested.mkdir()
            # The agent dir stays a write root, but Pi's own configuration in it
            # is denied after the root (AM-013): the loader must still work.
            pi_dirs, pi_files = pi_protected_paths(root/'pi')
            for cwd in (repo, nested):
                result = subprocess.run(['/usr/bin/sandbox-exec', '-p',
                                         seatbelt_profile([root], [root/'runtime', *pi_dirs], pi_files),
                                         node, str(probe), str(runtime), str(manifest_file), str(cwd), str(root/'pi')],
                                        capture_output=True, text=True, env=env, timeout=40)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout.splitlines()[-1])['native'])

    def test_pinned_memory_cli_uses_only_fixture_database_under_real_boundary(self):
        source = (Path.home() / 'Harness/GhClonedTools/pi-memory')
        if not source.exists() or not Path('/usr/bin/sandbox-exec').exists():
            self.skipTest('Requires supplied memory sources and macOS Seatbelt')
        host_only.skip_unless_outer_host(
            self, why='the memory CLI runs under a real sandbox-exec profile')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg, repo, memory, _ = integration_fixture(root)
            cfg.integration_sources['pi_memory'] = str(source)
            manifest = Integrations(cfg, root / 'runtime').prepare(repo, repo, 'implement', [], ['read'], [memory])
            profile = seatbelt_profile([memory, root / 'scratch'])
            env = {**os.environ, **manifest['environment'], 'PYTHONDONTWRITEBYTECODE':'1'}
            def run(*args):
                result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile,
                                         manifest['environment']['PI_MEMORY_CLI'], *args],
                                        capture_output=True, text=True, env=env, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)
            rendered = run('render', '--session', 'fixture-session', '--json')
            self.assertTrue(rendered['ok'])
            self.assertTrue(rendered['block'].strip(), 'An empty store still injects the memory protocol')
            self.assertTrue(run('remember', '--text', 'fixture observation', '--session', 'fixture-session', '--json')['ok'])
            self.assertTrue((memory / 'memory.db').exists())
            self.assertTrue(run('verify', '--json')['ok'])

    def test_memory_lifecycle_and_failure_are_enforced(self):
        pi = shutil.which('pi')
        node = shutil.which('node')
        source = (Path.home() / 'Harness/GhClonedTools/pi-memory/extensions/pi-memory/index.ts')
        if not pi or not node or not source.exists():
            self.skipTest('Requires the supplied Pi and pi-memory; no installation is attempted')
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            runtime = Path(resolve_pi_package(pi)['package_dir'])
        except PiPackageError as exc:
            self.skipTest(f'Installed Pi is not resolvable: {exc}')
        if not (runtime / 'dist/core/extensions/loader.js').exists():
            self.skipTest('Installed Pi does not expose its extension loader')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = root / 'memory'
            cli.write_text('#!/usr/bin/env python3.14\nimport json,sys\n'
                           'print(json.dumps({"ok": True, "block": "TEST MEMORY CONTEXT", '
                           '"text": "remembered"}))\n')
            cli.chmod(0o700)
            template = (Path(__file__).resolve().parents[1] / 'agent_harness'
                        / 'plugins' / 'pi_memory' / 'resources' / 'pi_memory_guard.ts')
            self.assertTrue(template.exists(), 'Mandatory memory requires a lifecycle/readiness adapter')
            guard = root / 'memory-guard.ts'
            guard.write_text(template.read_text().replace('__MEMORY_EXTENSION__', json.dumps(str(source))))
            env = {**os.environ, 'PI_MEMORY_CLI': str(cli), 'PI_CODING_AGENT_DIR': str(root / 'pi'),
                   'PI_OFFLINE': '1', 'JITI_FS_CACHE': 'false', 'TMPDIR': str(root)}
            probe = Path(__file__).parent / 'fixtures/pi_extension_probe.mjs'
            result = subprocess.run([node, str(probe), str(runtime), str(guard), str(root)],
                                    env=env, capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout.splitlines()[-1])['ready'])
            cli.write_text('#!/usr/bin/env python3.14\nprint(\'{"ok":false,"error":"denied"}\')\n')
            failed = subprocess.run([node, str(probe), str(runtime), str(guard), str(root)],
                                    env=env, capture_output=True, text=True, timeout=40)
            self.assertEqual(failed.returncode, 78, failed.stderr)
            self.assertIn('AGENT_MANAGER_SETUP_ERROR', failed.stderr)
            invalid = root / 'invalid.ts'
            for code in ('export default function(pi) {}', 'export default function( { invalid syntax'):
                invalid.write_text(code)
                guard.write_text(template.read_text().replace('__MEMORY_EXTENSION__', json.dumps(str(invalid))))
                failed = subprocess.run([node, str(probe), str(runtime), str(guard), str(root)],
                                        env=env, capture_output=True, text=True, timeout=40)
                self.assertEqual(failed.returncode, 78, failed.stderr)
                self.assertIn('AGENT_MANAGER_SETUP_ERROR', failed.stderr)
