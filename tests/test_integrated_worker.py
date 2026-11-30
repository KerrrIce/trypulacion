import contextlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.integrations import IntegrationError
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_report_recovery import ScriptedPi, report_text
from test_worker import git


FAKE = '''#!/usr/bin/env python3.14
import json,os,sys
prompt=sys.stdin.read()
if '--session-dir' in sys.argv:
    session_dir=sys.argv[sys.argv.index('--session-dir')+1]
    os.makedirs(session_dir,exist_ok=True)
    open(os.path.join(session_dir,'conversation.jsonl'),'w').write('{}\\n')
repair='could not read your final report' in prompt
if repair:
    # Recovery Task 1: the one report repair must be read-only. Try the real
    # writes a repairing worker must never be able to make, and keep operating
    # the surfaces it must keep (memory store, session dir above).
    outcome={}
    for name,path in (('source','repair-write.txt'),
                      ('extra',os.path.join('@EXTRA@','repair-grant.txt'))):
        try:
            open(path,'w').write('x')
            outcome[name]='written'
        except OSError as exc:
            outcome[name]='denied: '+str(exc.strerror)
    open(os.path.join(os.environ['PI_MEMORY_DIR'],'repair-memory'),'w').write('kept\\n')
    open(os.path.join(os.environ['TMPDIR'],'repair-attempts.json'),'w').write(json.dumps(outcome))
role=os.environ.get('AGENT_MANAGER_ROLE','implement')
denied=False
try:
    open('greeting.txt','w').write('hello')
except OSError:
    denied=True
open(os.path.join(os.environ['PI_MEMORY_DIR'],'exposure'),'a').write('used\\nPATH='+os.environ.get('PATH','')+'\\n')
print('AGENT_MANAGER_MEMORY_READY',file=sys.stderr)
report={'report_version':'2','role':role,'summary':'checked','complete':True,'status':'done',
        'questions':[],'risks':'','checks':[{'command':'inspect','passed':True,'evidence':str(denied)}]}
if role in ('task_review','final_review'):
    report.update(spec_verdict='pass',quality_verdict='pass',findings=[],reviewed_base='base',reviewed_head='head')
text=json.dumps(report)
try:
    malformed_first=open(os.path.join(os.path.dirname(os.path.realpath(__file__)),'report-mode')).read().strip()=='malformed-first'
except OSError:
    malformed_first=False
if malformed_first and not repair:
    text='My final report follows.\\n```json\\n'+text+'\\n```\\nThanks!'
print(json.dumps({'type':'agent_end','willRetry':False,'messages':[{'role':'assistant','provider':'zai',
      'model':'glm-5.3','stopReason':'stop','content':[{'type':'text','text':text}]}]}))
'''


class IntegratedWorkerTests(unittest.TestCase):
    """Real detached worker calls with a fake Pi: they need a real nested
    Seatbelt profile and ps, so they skip in-worker with OUTER-HOST-ONLY:
    (AM-010) and the manager runs them on the outer host."""

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, needs_ps=True, why="the detached worker runner needs real sandbox-exec and ps")
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        git(self.repo, 'init', '-q')
        self.home = self.root / 'home'
        self.home.mkdir()
        self.fake = self.root / 'pi'
        self.fake.write_text(FAKE)
        self.fake.chmod(0o700)
        self.cfg.pi_bin = str(self.fake)
        self.cfg.scratch_dir = str(self.root / 'scratch')
        self.cfg.save(self.home / 'config.json')
        self.store = Store(self.home / '.runtime')
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.stage = {'title':'greeting','task':'write greeting','acceptance':'greeting exists',
                      'skills':['ecc:error-handling'],'role':'implement'}

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def start(self, **kwargs):
        options = {'folder': self.repo, 'stage': self.stage, 'tools': ['read', 'write'], 'grants': [self.memory]}
        options.update(kwargs)
        result = self.workers.start(**options)
        self.assertEqual(result['status'], 'started', result)
        status = self.workers.wait(result['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        return result, status

    def test_each_preset_starts_a_real_call_with_role_skills_and_tools(self):
        # Task 7: all four bundled presets drive a real detached call. The
        # recorded stage carries the preset's role and skills (never the
        # preset field), and the call's tools are the preset's plus the
        # integration's memory/mcp additions — chosen because no explicit
        # tools were passed.
        plain = {'title': 'greeting', 'task': 'write greeting', 'acceptance': 'greeting exists'}
        for name, role, skills, tools in (
                ('implementer', 'implement', ['superpowers:test-driven-development'],
                 ['read', 'edit', 'write', 'bash', 'grep', 'find', 'ls']),
                ('debugger', 'implement',
                 ['superpowers:systematic-debugging', 'superpowers:test-driven-development',
                  'superpowers:verification-before-completion'],
                 ['read', 'edit', 'write', 'bash', 'grep', 'find', 'ls']),
                ('investigator', 'investigate', [], ['read', 'bash', 'grep', 'find', 'ls']),
                ('verifier', 'verify', ['superpowers:verification-before-completion'],
                 ['read', 'bash', 'grep', 'find', 'ls'])):
            with self.subTest(preset=name):
                result = self.workers.start(self.repo, {**plain, 'preset': name}, grants=[self.memory])
                self.assertEqual(result['status'], 'started', result)
                status = self.workers.wait(result['call_id'], 15)
                self.assertEqual(status['state'], 'finished', status)
                _, spec, _ = self.workers.read(result['call_id'])
                self.assertEqual(spec['stage']['role'], role)
                self.assertEqual(spec['stage']['skills'], skills)
                self.assertNotIn('preset', spec['stage'])
                self.assertEqual(spec['tools'], [*tools, 'remember', 'recall', 'mcp'])
                self.assertEqual(result['tools'], spec['tools'])

    def test_recorded_tools_prompt_and_command_use_the_same_pinned_resources(self):
        result,status=self.start()
        _,spec,_=self.workers.read(result['call_id'])
        self.assertEqual(spec['tools'],['read','write','remember','recall','mcp'])
        self.assertIn('ecc:error-handling',spec['integrations']['skills'])
        command=status['command']
        self.assertEqual(command[command.index('--tools')+1],','.join(spec['tools']))
        self.assertIn('-e',command)
        self.assertNotIn('--no-extensions',command)
        self.assertNotIn('memory-guard.ts', ' '.join(command))
        self.assertNotIn(spec['integrations']['pony_prompt'], command)
        self.assertTrue((self.memory/'exposure').exists())
        prompt=(self.workers.calls/result['call_id']/'prompt.txt').read_text()
        self.assertIn('Read and follow each assigned skill',prompt)

    def test_review_denies_repository_writes_but_keeps_memory(self):
        stage={**self.stage,'role':'task_review'}
        _,status=self.start(stage=stage,tools=['read'])
        report=json.loads(status['report'])
        self.assertEqual(report['checks'][0]['evidence'],'True')
        self.assertFalse((self.repo/'greeting.txt').exists())
        self.assertTrue((self.memory/'exposure').exists())
        _,spec,_=self.workers.read(status['call_id'])
        self.assertNotIn('mcp',spec['tools'])
        # Reviewers keep ordinary git access through the same accident guard.
        recorded=[line for line in (self.memory/'exposure').read_text().splitlines()
                  if line.startswith('PATH=')][0][5:]
        guard_bin=self.workers.scratch(status['call_id'])/'bin'
        self.assertEqual(recorded.split(os.pathsep)[0],str(guard_bin))
        self.assertTrue((guard_bin/'git').is_file())

    def test_manager_assignments_include_selected_ponytail_superpowers_and_ecc(self):
        assigned=['ponytail:ponytail-review','superpowers:verification-before-completion','ecc:change-impact']
        result,status=self.start(stage={**self.stage,'skills':assigned})
        _,spec,_=self.workers.read(result['call_id'])
        self.assertEqual(spec['integrations']['skills'], assigned)
        command=status['command']
        selected=[command[i+1] for i, value in enumerate(command) if value == '--skill']
        self.assertEqual(selected,spec['integrations']['skill_paths'])

    def test_start_without_memory_grant_writes_to_memory(self):
        # Q2 (2026-11-05): the profile's memory store is granted
        # automatically by start, so a call with no --grant still gets
        # memory_dir as a Seatbelt write root and a real write there works.
        result = self.workers.start(self.repo, self.stage, tools=['read', 'write'])
        self.assertEqual(result['status'], 'started', result)
        self.assertIn(str(self.memory), result['writable_paths'])
        status = self.workers.wait(result['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        self.assertTrue((self.memory / 'exposure').exists())
        profile = (self.workers.calls / result['call_id'] / 'sandbox.sb').read_text()
        self.assertIn(f'(subpath "{self.memory}")', profile)

    def test_resume_without_grants_readds_the_memory_grant(self):
        # The resumed-call writable-grant check passes because start re-adds
        # the automatic memory grant on every launch, explicit grants or not.
        first = self.workers.start(self.repo, self.stage, tools=['read', 'write'])
        self.assertEqual(first['status'], 'started', first)
        self.assertEqual(self.workers.wait(first['call_id'], 15)['state'], 'finished')
        resumed = self.workers.resume(first['call_id'], 'Verify again')
        self.assertEqual(resumed['status'], 'started', resumed)
        self.assertEqual(resumed['writable_paths'], [str(self.memory)])
        status = self.workers.wait(resumed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)

    def test_malformed_role_report_is_not_a_finished_stage(self):
        self.fake.write_text(FAKE.replace("'report_version':'2'", "'report_version':'wrong'"))
        started=self.workers.start(self.repo,self.stage,tools=['read'],grants=[self.memory])
        status=self.workers.wait(started['call_id'],15)
        self.assertEqual(status['state'],'failed')
        self.assertNotEqual(status['failure']['kind'],'exhausted')

    def test_one_read_only_repair_after_a_malformed_report(self):
        # Recovery Task 1: a malformed report gets exactly one same-conversation
        # repair. The repair process really runs: source and extra-grant writes
        # are denied by its Seatbelt profile, the mandatory memory store keeps
        # working, the source tree is unchanged, and every attempt's evidence
        # (argv, prompt, profile, responses) survives next to the original's.
        extra = self.root / 'extra-grant'
        extra.mkdir()
        self.fake.write_text(FAKE.replace('@EXTRA@', str(extra)))
        (self.fake.parent / 'report-mode').write_text('malformed-first')
        started = self.workers.start(self.repo, self.stage, tools=['read', 'write', 'bash'],
                                     grants=[self.memory, extra])
        self.assertEqual(started['status'], 'started', started)
        status = self.workers.wait(started['call_id'], 30)
        self.assertEqual(status['state'], 'finished', status.get('failure'))
        call_id, call_dir = started['call_id'], self.workers.calls / started['call_id']
        repair = status['report_repair']
        self.assertTrue(repair['attempted'])
        self.assertTrue(repair['succeeded'], repair)
        self.assertEqual(repair['before_tree'], repair['after_tree'])
        self.assertIn('```', (call_dir / 'report-attempt-0.txt').read_text())
        self.assertEqual(json.loads((call_dir / 'report-attempt-1.txt').read_text())['status'], 'done')
        self.assertEqual(json.loads(status['report'])['status'], 'done')
        attempts = json.loads((self.workers.scratch(call_id) / 'repair-attempts.json').read_text())
        self.assertIn('denied', attempts['source'], attempts)
        self.assertIn('denied', attempts['extra'], attempts)
        self.assertFalse((self.repo / 'repair-write.txt').exists())
        self.assertFalse((extra / 'repair-grant.txt').exists())
        self.assertTrue((self.memory / 'repair-memory').exists())
        self.assertTrue((self.workers.scratch(call_id) / 'session' / 'conversation.jsonl').exists())
        # The original work is preserved and remains the only change.
        self.assertIn('greeting.txt', status['changed'])
        self.assertNotIn('repair-write.txt', status['changed'])
        # The reduced launch: read-only tools, kept session, its own profile.
        command = status['repair_command']
        self.assertEqual(command[command.index('--tools') + 1], 'read,remember,recall')
        self.assertEqual(command[command.index('--session') + 1], repair['session'])
        self.assertNotIn('--session-dir', command)
        self.assertIn('could not read your final report',
                      (call_dir / 'report-repair-prompt.txt').read_text())
        repair_profile = (call_dir / 'report-repair.sb').read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', repair_profile)
        self.assertNotIn(f'(subpath "{extra}")', repair_profile)
        self.assertIn(f'(subpath "{self.memory}")', repair_profile)
        self.assertIn(f'(subpath "{self.workers.scratch(call_id)}")', repair_profile)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', repair_profile)
        original_profile = (call_dir / 'sandbox.sb').read_text()
        self.assertIn(f'(subpath "{self.repo}")', original_profile)
        self.assertIn(f'(subpath "{extra}")', original_profile)

    def test_unchanged_resume_keeps_bundle_when_project_and_sources_change(self):
        first,_ = self.start()
        _,original,_ = self.workers.read(first['call_id'])
        (self.repo / '.dev-repo.json').write_text('{invalid')
        (Path(self.cfg.integration_sources['ecc']) / 'skills/error-handling/SKILL.md').write_text('changed')
        resumed = self.workers.resume(first['call_id'], 'Verify again', tools=['read','write'])
        self.assertEqual(resumed['status'], 'started', resumed)
        status = self.workers.wait(resumed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        _,spec,_ = self.workers.read(resumed['call_id'])
        self.assertEqual(spec['integrations'], original['integrations'])
        self.assertIn('--fork', status['command'])

    def test_changed_selection_gets_new_attempt_without_mutating_original(self):
        first,_ = self.start()
        _,original,_ = self.workers.read(first['call_id'])
        resumed = self.workers.resume(first['call_id'], stage={**self.stage,'skills':['ecc:change-impact']})
        self.assertEqual(resumed['status'], 'started', resumed)
        status = self.workers.wait(resumed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        _,spec,_ = self.workers.read(resumed['call_id'])
        self.assertEqual(spec['integrations']['skills'], ['ecc:change-impact'])
        self.assertEqual(self.workers.read(first['call_id'])[1], original)

    def test_project_checks_merge_for_implement_and_verify_only(self):
        # Task 8: the project's default checks merge ahead of the stage's own
        # for implement and verify calls (a preset resolves the role), and are
        # ignored by investigate calls.
        (self.repo / '.trypulacion').mkdir(exist_ok=True)
        (self.repo / '.trypulacion' / 'checks.json').write_text(json.dumps({'checks': ['true']}))
        plain = {'title': 'greeting', 'task': 'write greeting', 'acceptance': 'greeting exists'}
        for stage, expected in ((
                {**plain, 'checks': ['test -d .']}, ['true', 'test -d .']),          # default implement
                ({**plain, 'preset': 'verifier'}, ['true']),                           # verify via preset
                ({**plain, 'role': 'verify'}, ['true']),                              # explicit verify
                ({**plain, 'role': 'investigate', 'checks': ['test -d .']},            # investigate ignores
                 ['test -d .'])):
            with self.subTest(role=stage.get('role') or stage.get('preset') or 'implement'):
                result = self.workers.start(self.repo, stage, grants=[self.memory])
                self.assertEqual(result['status'], 'started', result)
                status = self.workers.wait(result['call_id'], 15)
                self.assertEqual(status['state'], 'finished', status)
                _, spec, _ = self.workers.read(result['call_id'])
                self.assertEqual(spec['stage'].get('checks'), expected)
                self.assertEqual([item['command'] for item in status['harness_checks']], expected)

    def test_preset_only_resume_role_normalization(self):
        # Task 7 follow-up, fixed in Task 8: a preset-only replacement stage
        # cannot change a continued conversation's role (the preset expands
        # before the unchanged-role guard), while a same-role preset resume
        # keeps the pinned integrations.
        stage = {'title': 'greeting', 'task': 'write greeting', 'acceptance': 'greeting exists',
                 'role': 'implement', 'skills': ['superpowers:test-driven-development']}
        first, _ = self.start(stage=stage)
        _, original, _ = self.workers.read(first['call_id'])
        with self.assertRaisesRegex(IntegrationError, 'cannot change roles'):
            self.workers.resume(first['call_id'], 'Now verify it',
                                stage={'title': 'v', 'task': 'v', 'acceptance': 'v',
                                       'preset': 'verifier'})
        resumed = self.workers.resume(first['call_id'], 'Once more',
                                      stage={'title': 'greeting', 'task': 'write greeting',
                                             'acceptance': 'greeting exists',
                                             'preset': 'implementer'})
        self.assertEqual(resumed['status'], 'started', resumed)
        status = self.workers.wait(resumed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        _, spec, _ = self.workers.read(resumed['call_id'])
        self.assertEqual(spec['stage']['role'], 'implement')
        self.assertEqual(spec['integrations'], original['integrations'])  # pinned, unchanged

    def test_interactive_review_builds_cumulative_package_and_fresh_read_only_call(self):
        first,_ = self.start()
        (self.repo / 'main-fix.txt').write_text('main change')
        specification = self.root / 'approved.md'
        specification.write_text('Create a greeting')
        reviewed = self.workers.review(first['call_id'], specification, final=True, base_call=first['call_id'])
        self.assertEqual(reviewed['status'], 'started', reviewed)
        status = self.workers.wait(reviewed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        _,spec,_ = self.workers.read(reviewed['call_id'])
        self.assertIsNone(spec['resume'])
        self.assertEqual(spec['stage']['role'], 'final_review')
        self.assertNotIn('write', spec['tools'])
        package = json.loads(Path(reviewed['evidence_package']).read_text())
        self.assertIn('main-fix.txt', package['diff'])
        # Recovery Task 2: the package carries the controller's check evidence
        # and a plain-text patch sibling of the exact diff.
        patch = Path(package['diff_path'])
        self.assertEqual(patch, Path(reviewed['evidence_package']).with_suffix('.patch'))
        self.assertEqual(patch.read_text(), package['diff'])
        self.assertIn(str(patch), spec['stage']['task'])
        evidence = package['execution_evidence']
        self.assertEqual([entry['call_id'] for entry in evidence], [first['call_id']])
        # this stage ran no controller checks: that stays unavailable, never success
        self.assertIsNone(evidence[0]['harness_checks'])
        self.assertIsNone(evidence[0]['checks_passed'])
        self.assertEqual(evidence[0]['applicability'], 'unknown')
        self.assertFalse(evidence[0]['applies_to_review_head'])

    def test_interactive_review_evidence_labels_current_and_historical(self):
        # Recovery Task 2: interactive review carries the controller's own
        # check results with per-call applicability — the reviewed call's
        # checks prove the candidate, an earlier call's prove only its older
        # tree, and exact exit codes survive into the package.
        checked = {**self.stage, 'checks': ['true']}
        first, _ = self.start(stage=checked)
        (self.repo / 'main-fix.txt').write_text('main change\n')
        second, _ = self.start(stage=checked)
        specification = self.root / 'approved.md'
        specification.write_text('Create a greeting')
        reviewed = self.workers.review(second['call_id'], specification, base_call=first['call_id'])
        self.assertEqual(reviewed['status'], 'started', reviewed)
        package = json.loads(Path(reviewed['evidence_package']).read_text())
        evidence = package['execution_evidence']
        self.assertEqual([entry['call_id'] for entry in evidence],
                         [first['call_id'], second['call_id']])
        self.assertEqual([entry['applicability'] for entry in evidence], ['historical', 'current'])
        self.assertFalse(evidence[0]['applies_to_review_head'])
        self.assertTrue(evidence[1]['applies_to_review_head'])
        self.assertEqual(evidence[1]['harness_checks'][0]['command'], 'true')
        self.assertEqual(evidence[1]['harness_checks'][0]['exit_code'], 0)
        self.assertIs(evidence[1]['checks_passed'], True)
        self.assertTrue(evidence[1]['check_provenance']['source_unchanged'])
        patch = Path(package['diff_path'])
        self.assertEqual(patch.read_text(), package['diff'])
        _, spec, _ = self.workers.read(reviewed['call_id'])
        self.assertIn(str(patch), spec['stage']['task'])
        self.assertIn(reviewed['evidence_package'], spec['stage']['task'])
        status = self.workers.wait(reviewed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)

    def test_native_memory_does_not_require_private_wrapper_readiness_marker(self):
        self.fake.write_text(FAKE.replace("print('AGENT_MANAGER_MEMORY_READY',file=sys.stderr)", 'pass'))
        result = self.workers.start(self.repo, self.stage, tools=['read'], grants=[self.memory])
        status = self.workers.wait(result['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)

    def test_show_reviewer_findings(self):
        # Task 2: a review call's digest carries its verdicts, the reviewed
        # range and each finding on one bounded line.
        self.fake.write_text(FAKE.replace(
            "spec_verdict='pass',quality_verdict='pass',findings=[]",
            "spec_verdict='fail',quality_verdict='pass',"
            "findings=[{'severity':'important','file':'agent_harness/x.py',"
            "'evidence':'x is wrong','recommendation':'fix x'}]"))
        first, _ = self.start()
        specification = self.root / 'approved.md'
        specification.write_text('Create a greeting')
        reviewed = self.workers.review(first['call_id'], specification, base_call=first['call_id'])
        self.assertEqual(reviewed['status'], 'started', reviewed)
        status = self.workers.wait(reviewed['call_id'], 15)
        self.assertEqual(status['state'], 'finished', status)
        text = self.workers.show(reviewed['call_id'])
        self.assertIn('[important] agent_harness/x.py: ', text)
        self.assertIn('spec: fail', text)
        self.assertIn('fix x', text)


class PresetCatalogueTests(unittest.TestCase):
    """A preset's skill IDs face the same catalogue admission check as a
    hand-written stage's. That refusal happens before any snapshot or spawn,
    so unlike IntegratedWorkerTests this class needs no sandbox and also runs
    inside a worker boundary."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        git(self.repo, 'init', '-q')
        self.home = self.root / 'home'
        self.home.mkdir()
        self.cfg.scratch_dir = str(self.root / 'scratch')
        self.cfg.save(self.home / 'config.json')
        self.store = Store(self.home / '.runtime')
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.stage = {'title': 'greeting', 'task': 'write greeting',
                      'acceptance': 'greeting exists'}

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_preset_skills_checked_against_catalogue(self):
        # A preset naming a skill the worker catalogue does not admit is
        # refused with exactly a hand-written stage's needs_setup reason.
        with mock.patch.object(worker_module, 'PRESETS',
                               {'implementer': {'role': 'implement',
                                                'skills': ['superpowers:brainstorming'],
                                                'tools': ['read', 'bash']}}):
            preset = self.workers.start(self.repo, {**self.stage, 'preset': 'implementer'},
                                        grants=[self.memory])
        handwritten = self.workers.start(self.repo, {**self.stage,
                                                     'skills': ['superpowers:brainstorming']},
                                         grants=[self.memory])
        self.assertEqual(preset['status'], 'needs_setup')
        self.assertIn('superpowers:brainstorming', preset['reason'])
        self.assertEqual((preset['status'], preset['reason']),
                         (handwritten['status'], handwritten['reason']))

    def test_real_preset_skills_are_admitted_by_the_catalogue(self):
        # The bundled implementer preset's skill is admitted by the fixture's
        # catalogue. The memory store is granted automatically now, so the
        # in-sandbox refusal pinning admission is a deliberately bad memory_dir
        # (overlapping the repository), never the preset's skill.
        self.cfg.memory_dir = str(self.repo / 'memory-inside')
        result = self.workers.start(self.repo, {**self.stage, 'preset': 'implementer'})
        self.assertEqual(result['status'], 'needs_setup')
        self.assertIn('memory', result['reason'].lower())
        self.assertNotIn('superpowers:test-driven-development', result['reason'])


class AutomaticMemoryGrantTests(unittest.TestCase):
    """Q2 (2026-11-05): an integrated Pi start grants the profile's memory
    store automatically. Real Integrations.prepare runs; only the detached
    runner spawn is mocked (the ProjectChecksTests pattern), so these need
    no Seatbelt and also run inside a worker boundary."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        git(self.repo, 'init', '-q')
        self.home = self.root / 'home'
        self.home.mkdir()
        self.cfg.scratch_dir = str(self.root / 'scratch')
        self.cfg.save(self.home / 'config.json')
        self.store = Store(self.home / '.runtime')
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.stage = {'title': 'greeting', 'task': 'write greeting',
                      'acceptance': 'greeting exists', 'skills': ['ecc:error-handling'],
                      'role': 'implement'}

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    @contextlib.contextmanager
    def spawned(self):
        """start() with only its runner spawn mocked: the recorded spec shows
        exactly what start() would launch, without a real detached runner."""
        real = worker_module.subprocess
        spawn = mock.Mock(return_value=types.SimpleNamespace(pid=4242))
        worker_module.subprocess = types.SimpleNamespace(
            Popen=spawn, run=real.run, DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        try:
            yield spawn
        finally:
            worker_module.subprocess = real

    def started_spec(self, **options):
        with self.spawned():
            result = self.workers.start(self.repo, options.pop('stage', self.stage), **options)
        self.assertEqual(result['status'], 'started', result)
        _, spec, _ = self.workers.read(result['call_id'])
        return result, spec

    def refused(self, **changes):
        self.cfg.memory_dir = str(changes.pop('memory_dir'))
        result = self.workers.start(self.repo, self.stage, tools=['read'])
        self.assertEqual(result['status'], 'needs_setup', result)
        self.assertIn('memory', result['reason'].lower())
        self.assertNotIn('missing_write_path', result)
        self.assertEqual(list(self.workers.calls.glob('*/call.json')), [])
        return result

    def test_start_grants_memory_automatically_with_no_explicit_grant(self):
        result, spec = self.started_spec(tools=['read', 'write'])
        self.assertEqual(spec['writable_paths'], [str(self.memory)])
        self.assertEqual(result['writable_paths'], [str(self.memory)])

    def test_explicit_memory_grant_is_not_duplicated(self):
        _, spec = self.started_spec(tools=['read'], grants=[self.memory])
        self.assertEqual(spec['writable_paths'], [str(self.memory)])

    def test_other_explicit_grants_keep_working(self):
        extra = self.root / 'extra-grant'
        extra.mkdir()
        _, spec = self.started_spec(tools=['read'], grants=[extra])
        self.assertEqual(spec['writable_paths'], [str(extra), str(self.memory)])

    def test_review_role_keeps_only_its_memory_store(self):
        _, spec = self.started_spec(tools=['read'], stage={**self.stage, 'role': 'task_review'})
        self.assertEqual(spec['writable_paths'], [str(self.memory)])

    def test_home_memory_dir_is_refused_before_any_snapshot(self):
        self.refused(memory_dir=Path.home())

    def test_runtime_memory_dir_is_refused_before_any_snapshot(self):
        self.refused(memory_dir=self.store.root)

    def test_repository_memory_dir_is_refused_before_any_snapshot(self):
        self.refused(memory_dir=self.repo / 'memory-inside')

    @contextlib.contextmanager
    def scripted_pi(self, launches):
        """The WorkflowRecoveryWiringTests pattern: only the harness's own
        launches (the detached runner, the sandbox-exec worker command) are
        scripted, so the real runner body — real profile bytes, real command
        argv — runs in-process. Applying the Seatbelt profile itself needs
        the outer host; IntegratedWorkerTests keeps that proof."""
        real = worker_module.subprocess.Popen
        pi = ScriptedPi(launches)
        with mock.patch.object(worker_module.subprocess, "Popen", pi):
            yield pi

    def status_of(self, call_id):
        return json.loads((self.workers.calls / call_id / 'status.json').read_text())

    def test_launch_command_and_profile_carry_the_automatic_memory_root(self):
        # The sandbox-runnable companion of IntegratedWorkerTests'
        # test_start_without_memory_grant_writes_to_memory: with no --grant,
        # the recorded launch command runs sandbox-exec against a profile
        # whose write roots contain the automatic memory root (and the
        # repository). Only applying that profile is left to the outer host.
        with self.scripted_pi([{'text': report_text()}]) as pi:
            result = self.workers.start(self.repo, self.stage, tools=['read', 'write'])
            self.assertEqual(result['status'], 'started', result)
            self.assertEqual(result['writable_paths'], [str(self.memory)])
            self.workers.run(result['call_id'])
        status = self.status_of(result['call_id'])
        self.assertEqual(status['state'], 'finished', status.get('failure'))
        self.assertEqual(status['command'][:2], ['/usr/bin/sandbox-exec', '-f'])
        profile = Path(status['command'][2]).read_text()
        self.assertIn(f'(subpath "{self.memory}")', profile)
        self.assertIn(f'(subpath "{self.repo}")', profile)

    def test_resume_after_a_finished_call_readds_the_memory_grant(self):
        # The sandbox-runnable companion of IntegratedWorkerTests'
        # test_resume_without_grants_readds_the_memory_grant: after a call
        # that really finished through the runner body, a resume with no
        # grants starts again with exactly the automatic memory grant and
        # finishes once more through the same path.
        with self.scripted_pi([{'text': report_text()}, {'text': report_text()}]):
            first = self.workers.start(self.repo, self.stage, tools=['read', 'write'])
            self.assertEqual(first['status'], 'started', first)
            self.workers.run(first['call_id'])
            self.assertEqual(self.status_of(first['call_id'])['state'], 'finished')
            resumed = self.workers.resume(first['call_id'], 'Verify again')
            self.assertEqual(resumed['status'], 'started', resumed)
            self.assertEqual(resumed['writable_paths'], [str(self.memory)])
            self.workers.run(resumed['call_id'])
            self.assertEqual(self.status_of(resumed['call_id'])['state'], 'finished')

    def test_only_memory_roles_get_the_automatic_grant(self):
        grant = str(Path(self.cfg.memory_dir).expanduser().resolve())
        for role in ('implement', 'investigate', 'verify', 'task_review', 'final_review'):
            self.assertEqual(worker_module.automatic_memory_grant(self.cfg, role, 'pi', True), grant)
        # A future role — the planned maintenance launch — never receives it.
        self.assertIsNone(worker_module.automatic_memory_grant(self.cfg, 'maintenance', 'pi', True))
        # jcode has no memory extension; legacy mode has no integrations.
        self.assertIsNone(worker_module.automatic_memory_grant(self.cfg, 'implement', 'jcode', True))
        self.assertIsNone(worker_module.automatic_memory_grant(self.cfg, 'implement', 'pi', False))
        self.cfg.memory_dir = None
        self.assertIsNone(worker_module.automatic_memory_grant(self.cfg, 'implement', 'pi', True))

    def test_maintenance_role_launch_is_refused_before_any_grant(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported stage role'):
            self.workers.start(self.repo, {**self.stage, 'role': 'maintenance'}, tools=['read'])
        self.assertEqual(list(self.workers.calls.glob('*')), [])
