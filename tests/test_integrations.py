import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_harness
from agent_harness.config import Config
from agent_harness.integrations import IntegrationError, Integrations, JCODE_OVERLAY, verify_jcode_home

#: The fixture's own copies of the plugin skill lists (test_manager_qualification
#: keeps the same deliberate duplication): importing them from
#: agent_harness.plugins.* would load plugin packages in every process that
#: imports this module, including the subprocess plugin tests that assert a
#: disabled plugin's package stays unloaded.
FIXTURE_MAIN_ECC = ["change-impact", "agent-harness-construction", "contract-first",
                    "agent-introspection-debugging", "python-patterns", "error-handling",
                    "content-hash-cache-pattern", "regex-vs-llm-structured-text", "security-review",
                    "agent-security-hardening", "coding-standards", "module-regression", "ai-regression-testing"]
FIXTURE_WORKER_ECC = ["python-patterns", "error-handling", "content-hash-cache-pattern",
                      "regex-vs-llm-structured-text", "security-review", "agent-security-hardening",
                      "coding-standards", "change-impact"]
FIXTURE_PONYTAIL_SKILLS = ["ponytail-review", "ponytail-audit", "ponytail-gain", "ponytail-debt",
                           "ponytail-help"]


def integration_fixture(root):
    sources = {}
    names = {
        'ecc': FIXTURE_MAIN_ECC,
        'superpowers': ['using-superpowers', 'test-driven-development', 'verification-before-completion',
                        'systematic-debugging', 'subagent-driven-development', 'requesting-code-review'],
        'ponytail': ['ponytail', *FIXTURE_PONYTAIL_SKILLS],
        'pi_memory': [],
    }
    for package, skills in names.items():
        source = root / 'sources' / package
        source.mkdir(parents=True)
        sources[package] = str(source)
        for name in skills:
            folder = source / 'skills' / name
            folder.mkdir(parents=True)
            (folder / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Guidance for {name}\n---\n'
                                            f'# {name}\nOriginal {name} guidance.\n')
    memory = Path(sources['pi_memory'])
    pony = Path(sources['ponytail']) / 'pi-extension/index.js'
    pony.parent.mkdir()
    pony.write_text('export default function(pi) {}\n')
    (memory / 'extensions/pi-memory').mkdir(parents=True)
    (memory / 'extensions/pi-memory/index.ts').write_text('export default function(pi) {}\n')
    (memory / 'bin').mkdir()
    cli = memory / 'bin/memory'
    cli.write_text('print("memory")\n')
    cli.chmod(0o700)
    for name in ('extensions/pi-memory/tools.json', 'lib/memlib.py', 'lib/schema.sql', 'prompts/inject.jinja2'):
        file = memory / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('fixture\n')
    store = root / 'memory'
    store.mkdir()
    repo = root / 'repo'
    repo.mkdir()
    from tests.profile_fixtures import LegacyConfig
    cfg = LegacyConfig(integration_mode='superpowers', integration_sources=sources, memory_dir=str(store))
    manifest = {'version': 1, 'worker': {
        'skills': [str(Path(sources['ecc']) / 'skills' / name) for name in FIXTURE_WORKER_ECC],
        'append_system_prompt': [str(Path(sources['ponytail']) / 'skills/ponytail/SKILL.md')]},
        'created_paths': ['anything setup owns']}
    (repo / '.dev-repo.json').write_text(json.dumps(manifest))
    return cfg, repo, store, manifest


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, self.project = integration_fixture(self.root)
        # The probe cache is derived from the configured scratch dir: keep the
        # consult inside this task-owned temp world.
        self.cfg.scratch_dir = str(self.root / 'scratch')
        patcher = mock.patch.dict('os.environ', {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.integrations = Integrations(self.cfg, self.root / 'runtime')

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, **changes):
        options = {'folder': self.repo, 'repository': self.repo, 'role': 'implement',
                   'skills': ['ecc:error-handling'], 'tools': ['bash'], 'grants': [self.memory]}
        options.update(changes)
        return self.integrations.prepare(**options)

    def test_missing_optional_ponytail_and_memory_do_not_block_new_call(self):
        import shutil
        shutil.rmtree(self.cfg.integration_sources['ponytail'])
        shutil.rmtree(self.cfg.integration_sources['pi_memory'])
        result = self.prepare(skills=[], grants=[])
        self.assertNotIn('remember', result['tools'])
        self.assertIsNone(result['memory_dir'])
        self.assertFalse(any('ponytail' in path or 'pi-memory' in path
                             for path in result['native_extensions']))
        self.assertTrue(any('ponytail' in warning for warning in result['warnings']))
        self.assertTrue(any('pi_memory' in warning for warning in result['warnings']))

    def test_missing_memory_store_is_reported(self):
        self.cfg.memory_dir = None
        result = self.prepare(skills=[], grants=[])
        self.assertTrue(any('pi_memory' in warning for warning in result['warnings']))

    def test_legacy_requested_rtk_degrades_when_missing_or_unqualified(self):
        self.cfg.worker_output_filter = 'rtk'
        for version, detail in ((None, 'rtk not found'), ('1.0.0', 'rtk is too old')):
            with self.subTest(version=version), \
                    mock.patch('agent_harness.output_filters.qualify_rtk', return_value={
                        'qualified': False, 'version': version, 'detail': detail}), \
                    mock.patch('agent_harness.output_filters.resolve_rtk_bin', return_value=None):
                manifest = self.prepare()
                self.assertFalse(manifest['worker_output_filter']['enabled'])
                self.assertEqual(manifest['worker_output_filter']['mode'], 'rtk')
                self.assertIn(detail, manifest['worker_output_filter']['detail'])
                self.assertTrue(any('rtk' in warning.lower() and detail in warning for warning in manifest['warnings']))
                self.assertFalse(any('rtk_extension' in path for path in manifest['native_extensions']))

    def test_project_switches_disable_optional_extensions(self):
        directory = self.repo / '.trypulacion'
        directory.mkdir()
        (directory / 'config.json').write_text(json.dumps({'plugins': {
            'ponytail': {'enabled': False}, 'pi_memory': {'enabled': False}}}))
        result = self.prepare(skills=[], grants=[])
        self.assertEqual(result['native_extensions'], [])
        self.assertIsNone(result['memory_dir'])
        self.assertIsNone(result['pony_prompt'])
        self.assertFalse(result['extension_discovery'])

    def test_plugin_source_override_is_used_for_manifest_admission(self):
        original = self.cfg.integration_sources['ponytail']
        self.cfg.integration_sources = {**self.cfg.integration_sources, 'ponytail': str(self.root / 'old')}
        self.cfg.plugins = {'ponytail': {'source': original}}
        self.assertIsNotNone(self.prepare(skills=[])['pony_prompt'])

    def test_manager_prompt_runs_without_missing_plugins(self):
        self.cfg.integration_sources = {}
        prompt, manifest = self.integrations.manager_prompt(self.repo, self.repo)
        self.assertIn('Available Superpowers workflows', prompt)
        self.assertIsNone(manifest['pony_prompt'])

    def test_manager_prompt_runs_when_superpowers_bootstrap_is_missing(self):
        (Path(self.cfg.integration_sources['superpowers']) / 'skills/using-superpowers/SKILL.md').unlink()
        prompt, manifest = self.integrations.manager_prompt(self.repo, self.repo)
        self.assertNotIn('superpowers', manifest['plugins'])
        self.assertIn('Available Superpowers workflows', prompt)

    def test_recorded_manager_manifest_keeps_required_bootstrap(self):
        self.cfg.integration_sources = {}
        _, manifest = self.integrations.manager_prompt(self.repo, self.repo)
        manifest.pop('plugins', None)
        with self.assertRaises(IntegrationError):
            self.integrations.manager_prompt(self.repo, self.repo, pinned=manifest)

    def test_explicit_non_pi_extension_requests_are_refused(self):
        self.cfg.integration_sources = {}
        for tool in ('remember', 'recall', 'mcp', 'graph_query'):
            with self.subTest(tool=tool), self.assertRaisesRegex(IntegrationError, tool):
                self.prepare(runtime='codex', skills=[], tools=['read', tool], grants=[])
        with self.assertRaisesRegex(IntegrationError, 'graphify-query'):
            self.prepare(runtime='codex', skills=['harness:graphify-query'], tools=['read'], grants=[])

    def test_explicit_selection_of_missing_plugin_is_refused(self):
        self.cfg.plugins = {'ecc': {'enabled': False}, 'pi_memory': {'enabled': False}}
        with self.assertRaisesRegex(IntegrationError, 'ecc:error-handling'):
            self.prepare(skills=['ecc:error-handling'], tools=['read'])

    def test_explicit_memory_tools_require_the_memory_plugin(self):
        self.cfg.plugins = {'pi_memory': {'enabled': False}}
        for tool in ('remember', 'recall'):
            with self.subTest(tool=tool), self.assertRaisesRegex(IntegrationError, tool):
                self.prepare(skills=[], tools=['read', tool])

    def test_graph_tool_does_not_depend_on_memory_plugin(self):
        self.cfg.graphify = {'enabled': True}
        self.cfg.plugins = {'pi_memory': {'enabled': False}}
        result = self.prepare(skills=['harness:graphify-query'], tools=['read'], grants=[])
        self.assertIn('graph_query', result['tools'])

    def test_import_selects_only_assigned_skills_and_normalizes_tools(self):
        before = (self.repo / '.dev-repo.json').read_bytes()
        result = self.prepare()
        self.assertEqual(result['skills'], ['ecc:error-handling'])
        self.assertEqual(result['tools'], ['bash', 'remember', 'recall', 'mcp', 'read'])
        self.assertEqual(sum(s.startswith('ecc:') for s in result['available_skills']), 8)
        self.assertEqual((self.repo / '.dev-repo.json').read_bytes(), before)
        self.assertIn('PONYTAIL MODE ACTIVE', Path(result['pony_prompt']).read_text())
        self.assertNotIn('--no-extensions', result['worker_flags'])
        self.assertEqual(result['extension_policy'], 'native')
        self.assertNotIn(str(Path(result['bundle']) / 'memory-guard.ts'), result['worker_flags'])
        self.assertNotIn(result['pony_prompt'], result['worker_flags'])

    def test_manifest_records_extension_discovery_per_role(self):
        # Stage 5 (s5-reviewer-no-discovery): the manifest is the provenance a
        # review record shows — reviewers load only harness-selected extensions
        # (extension_discovery false), implementers keep discovery exactly as
        # today (true). The flag itself never rides in worker_flags.
        implement = self.prepare()
        self.assertTrue(implement['extension_discovery'])
        self.assertNotIn('--no-extensions', implement['worker_flags'])
        for role in ('task_review', 'final_review'):
            with self.subTest(role=role):
                review = self.prepare(role=role, tools=['read'])
                self.assertIs(review['extension_discovery'], False)
                self.assertEqual(review['role'], role)
                self.assertNotIn('--no-extensions', review['worker_flags'])
                # The explicit -e leaves a reviewer still loads are unchanged.
                leaves = [flag for i, flag in enumerate(review['worker_flags'])
                          if i and review['worker_flags'][i - 1] == '-e']
                self.assertTrue(leaves)

    def test_prepare_computes_the_bundle_hashes_once(self):
        # Task 6a review carry-over: prepare computed the identical
        # bundle-hash mapping twice; the duplicate assignment is dead code and
        # must stay deleted (maintenance_bundle keeps its own single one).
        source = Path(agent_harness.integrations.__file__).read_text()
        prepare_body = source[source.index("    def prepare("):source.index("    def maintenance_bundle")]
        self.assertEqual(prepare_body.count(
            'hashes = {key: hashlib.sha256(value[0]).hexdigest() '
            'for key, value in sorted(files.items())}'), 1)

    def test_pinned_bundle_bytes_survive_the_plugin_split(self):
        # Item 6c: the pi-memory and bundle-plugin knowledge moved behind the
        # lookup, but the pinned bundle bytes must not move with it. These are
        # the sha256 of each plugin-owned bundle file for this deterministic
        # fixture, frozen on the pre-move tree; only memory-cli is constructed
        # (its shebang names the running interpreter).
        import hashlib
        import sys
        result = self.prepare(skills=['ecc:error-handling', 'ponytail:ponytail-review',
                                      'superpowers:verification-before-completion'])
        bundle = Path(result['bundle'])
        frozen = {'ponytail.txt': 'f27699a28c3f9ab8356e7a004f926a2768537172a6d8dd82dd9c517af97bd4f2',
                  'pi-memory/extensions/pi-memory/index.ts':
                      '166bb7bb49e9e1721f586470ba2aeeaf80f7d9d43fe9025515af97ae70610179',
                  'pi-memory/bin/memory':
                      '7655fa881bcfed9223f17a45c983ab5702f5ac499e399e326a0ff461f4ce2dbb',
                  'harness-mapping.md':  # re-frozen for Publish 3 (the product name in the text)
                      '72f06a3eb8f7ed233e42158e6f7ae47d8bcbbd368a3aebbaf22c86a6fdc1dc6c',
                  'superpowers/skills/test-driven-development/SKILL.md':
                      '54dae7860739101daad49148c81e0e402c5923dffbd426cf60d1177395b6fb1c'}
        for key, digest in frozen.items():
            self.assertEqual(hashlib.sha256((bundle / key).read_bytes()).hexdigest(), digest, key)
        cli = (f"#!{sys.executable}\nimport runpy\nfrom pathlib import Path\n"
               "runpy.run_path(str(Path(__file__).parent / 'pi-memory/bin/memory'), run_name='__main__')\n")
        self.assertEqual((bundle / 'memory-cli').read_bytes(), cli.encode())
        self.assertIn('memory-cli', result['executables'])
        jcode = self.integrations.prepare(self.repo, self.repo, 'implement', [], ['read'],
                                          [self.memory], runtime='jcode')
        # jcode_mapping.md carries the product name; re-frozen for Publish 3.
        self.assertEqual(hashlib.sha256((Path(jcode['bundle']) / JCODE_OVERLAY).read_bytes()).hexdigest(),
                         '376ec7677ea0de40dc37fb6b4c0dd4b1b1c3292e3a7995de1e4fc6fb961c3c0e')

    def test_resolves_manifest_from_job_folder_not_worker_cwd(self):
        sub = self.repo / 'src'
        sub.mkdir()
        result = self.prepare(folder=sub)
        self.assertEqual(result['project_root'], str(self.repo))

    def test_main_only_skill_cannot_be_delegated(self):
        with self.assertRaisesRegex(IntegrationError, 'not available'):
            self.prepare(skills=['ecc:contract-first'])

    def test_required_memory_grant_is_not_invented(self):
        with self.assertRaisesRegex(IntegrationError, 'memory.*grant'):
            self.prepare(grants=[])

    def test_missing_selected_skill_fails_but_unused_optional_skill_warns(self):
        path = Path(self.cfg.integration_sources['ecc']) / 'skills/error-handling/SKILL.md'
        path.unlink()
        with self.assertRaisesRegex(IntegrationError, 'not available'):
            self.prepare()
        result = self.prepare(skills=[])
        self.assertTrue(result['warnings'])
        self.assertEqual(result['tools'], ['bash', 'remember', 'recall', 'mcp'])

    def test_invalid_manifest_and_escaping_paths_are_rejected(self):
        file = self.repo / '.dev-repo.json'
        for value in ('{', json.dumps({'version': 2}),
                      json.dumps({'version': True}),
                      json.dumps({'version': 1, 'worker': {'skills': ['../outside']}})):
            file.write_text(value)
            with self.subTest(value=value), self.assertRaises(IntegrationError):
                self.prepare()

    def test_symlink_escape_is_rejected(self):
        skill = Path(self.cfg.integration_sources['ecc']) / 'skills/error-handling'
        outside = self.root / 'evil.md'
        outside.write_text('override')
        (skill / 'reference.md').symlink_to(outside)
        with self.assertRaisesRegex(IntegrationError, 'escape'):
            self.prepare()

    def test_resume_uses_pinned_sources_and_detects_bundle_tampering(self):
        first = self.prepare()
        (self.repo / '.dev-repo.json').write_text('{}')
        (Path(self.cfg.integration_sources['ecc']) / 'skills/error-handling/SKILL.md').write_text('changed')
        self.integrations.verify(first)
        self.assertIn('Original', Path(first['skill_paths'][0], 'SKILL.md').read_text())
        Path(first['pony_prompt']).write_text('tampered')
        with self.assertRaisesRegex(IntegrationError, 'changed'):
            self.integrations.verify(first)

    def test_debugging_dependency_closure_and_reviewer_tools(self):
        result = self.prepare(role='task_review', skills=['superpowers:systematic-debugging'], tools=['read'])
        self.assertEqual(set(result['skills']), {'superpowers:systematic-debugging',
                         'superpowers:test-driven-development', 'superpowers:verification-before-completion'})
        with self.assertRaisesRegex(IntegrationError, 'review.*read-only'):
            self.prepare(role='task_review', tools=['bash'])

    def test_memory_store_cannot_reopen_repository_or_runtime_writes(self):
        for path in (self.repo, self.repo / 'memory', self.root, self.root / 'runtime/memory'):
            self.cfg.memory_dir = str(path)
            with self.subTest(path=path), self.assertRaisesRegex(IntegrationError, 'separate'):
                self.prepare(grants=[path])

    def test_cross_namespace_frontmatter_collision_is_rejected(self):
        file = Path(self.cfg.integration_sources['superpowers']) / 'skills/test-driven-development/SKILL.md'
        file.write_text(file.read_text().replace('name: test-driven-development', 'name: error-handling'))
        with self.assertRaisesRegex(IntegrationError, 'collision'):
            self.prepare(skills=['ecc:error-handling', 'superpowers:test-driven-development'])

    def test_baselines_are_required_without_project_ecc_manifest(self):
        (self.repo / '.dev-repo.json').unlink()
        result = self.prepare(skills=[])
        self.assertFalse(any(s.startswith('ecc:') for s in result['available_skills']))
        self.assertIn('remember', result['tools'])

    def test_manager_delivery_has_bootstrap_and_harness_mapping(self):
        text, manifest = self.integrations.manager_prompt(self.repo, self.repo)
        self.assertIn('using-superpowers', text)
        self.assertIn('PONYTAIL MODE ACTIVE', text)
        self.assertIn('Do not use native subagents', text)
        self.assertEqual(sum(e['id'].startswith('ecc:') for e in manifest['catalogue']), 13)

    def test_manager_can_assign_ponytail_helpers_with_superpowers_and_ecc(self):
        result = self.prepare(skills=['ponytail:ponytail-review', 'superpowers:verification-before-completion',
                                      'ecc:change-impact'])
        self.assertEqual(len(result['skill_paths']), 3)
        self.assertTrue(all((Path(p) / 'SKILL.md').exists() for p in result['skill_paths']))
        with self.assertRaisesRegex(IntegrationError, 'not available'):
            self.prepare(skills=['ponytail:unknown'])

    def test_mcp_is_available_to_implementation_but_not_read_only_review(self):
        self.assertIn('mcp', self.prepare()['tools'])
        self.assertNotIn('mcp', self.prepare(role='task_review', tools=['read'])['tools'])
        with self.assertRaisesRegex(IntegrationError, 'read-only'):
            self.prepare(role='task_review', tools=['read','mcp'])
