import contextlib
import io
import json
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

# The sibling helper modules are plain top-level modules, importable however
# this suite is invoked (the same convention test_worker uses).
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_harness import ensure_user_session
from agent_harness import cli
from test_integrations import integration_fixture
from test_worker import git


class IntegrationCLITests(unittest.TestCase):
    def setUp(self):
        ensure_user_session(self)  # submit/answer are the user's commands, never a job's
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, _, _ = integration_fixture(self.root)
        git(self.repo, 'init', '-q')
        self.home = self.root / 'profile'
        self.home.mkdir()
        self.cfg.save(self.home / 'config.json')

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(['--home', str(self.home), *args])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_role_catalogues_and_inspect_do_not_activate_skills_or_change_setup(self):
        before = (self.repo / '.dev-repo.json').read_bytes()
        for role, count in (('manager', 13), ('worker', 8)):
            code, output, err = self.run_cli('skills', 'list', '--folder', str(self.repo), '--role', role)
            self.assertEqual(code, 0, err)
            entries = json.loads(output)['skills']
            self.assertEqual(sum(e['id'].startswith('ecc:') for e in entries), count)
            self.assertEqual(sum(e['id'].startswith('ponytail:') for e in entries), 5)
        code, output, err = self.run_cli('skills', 'inspect', 'ecc:error-handling', '--folder', str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertIn('Original error-handling guidance', json.loads(output)['instructions'])
        self.assertEqual((self.repo / '.dev-repo.json').read_bytes(), before)
        self.assertFalse((self.home / '.runtime/integration-bundles').exists())

    def test_submit_without_design_is_durable_and_answer_accepts_spec_without_calls(self):
        with patch('agent_harness.providers.CLIProviders.invoke', side_effect=AssertionError('No model calls')):
            code, output, err = self.run_cli('submit', 'greeting', '--folder', str(self.repo))
            self.assertEqual(code, 0, err)
            job = json.loads(output)
            self.assertEqual(job['status'], 'paused_input')
            file = self.root / 'approved.md'
            file.write_text('Create a greeting')
            code, output, err = self.run_cli('answer', job['id'], '--spec', str(file))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(output)['status'], 'queued')

    def test_submit_reports_cli_error_without_json_blob(self):
        from agent_harness.runtimes.base import ProviderError
        spec = self.root / 'approved.md'
        spec.write_text('Create a greeting')
        # Claude reports an object; Codex reports a list of error events.
        for body in ('{"type": "result", "is_error": true, "result": "Not logged in. Please log in."}',
                     '[{"type": "error", "message": "Not logged in. Please log in."}]'):
            with self.subTest(body=body[:12]), warnings.catch_warnings(), \
                    patch('agent_harness.providers.CLIProviders.greet_for_quota', side_effect=ProviderError(body)):
                warnings.simplefilter('ignore', ResourceWarning)
                code, out, err = self.run_cli('submit', 'greeting', '--folder', str(self.repo), '--spec', str(spec))
                self.assertEqual(code, 1)
                self.assertIn('Not logged in. Please log in.', err)
                self.assertNotIn('"type"', err)
                self.assertEqual(len(err.splitlines()), 1)

    def test_help_describes_greeting_and_profile_timezone(self):
        for args, expected in ((('submit', '--help'), 'small model call'),
                               (('set-reset', '--help'), "profile's timezone")):
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            self.assertIn(expected, ' '.join(out.split()))

    def test_global_codex_install_requires_explicit_scope(self):
        with patch('agent_harness.cli.install_skill', return_value=[]) as install:
            code, _, err = self.run_cli('install-skill', '--codex', '--dry-run')
            self.assertEqual(code, 1)
            self.assertIn('--scope global', err)
            install.assert_not_called()
            code, _, err = self.run_cli('install-skill', '--codex', '--scope', 'global', '--dry-run')
            self.assertEqual(code, 0, err)
            install.assert_called_once()

    def test_report_schema_exposes_review_contract(self):
        code, output, err = self.run_cli('worker', 'schema', '--role', 'task_review')
        self.assertEqual(code, 0, err)
        self.assertIn('findings', json.loads(output)['required'])
