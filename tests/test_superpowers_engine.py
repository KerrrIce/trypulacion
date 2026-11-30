import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_harness as legacy
from agent_harness.contract import OUTER_HOST_EVIDENCE, PLAN_V2_SCHEMA, REVIEW_V2_SCHEMA
from agent_harness.engine import Engine
from agent_harness.folder import Folder
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from agent_harness.workflow import SuperpowersWorkflow, write_review_package
from test_integrations import integration_fixture


def important(file):
    return {'severity': 'important', 'file': file, 'evidence': 'missing detail',
            'recommendation': 'fix it'}


def blocking_review(**changes):
    return {'spec_verdict': 'fail', 'findings': [important('a.py')], **changes}


class Providers(legacy.FakeProviders):
    def __init__(self, now):
        super().__init__(now)
        self.plan_stages = []

    def invoke(self, provider, role, effort, prompt, cwd, schema=None, **kwargs):
        if schema is PLAN_V2_SCHEMA:
            self.calls.append({'role':role,'schema':schema,'prompt':prompt})
            stage={**legacy.STAGE,'role':'implement','skills':getattr(self,'selected_skills',['ecc:error-handling']),
                   'checks':['true']}
            stages=self.plan_stages.pop(0) if self.plan_stages else [stage]
            return json.dumps({'stages':stages,'permission_requests':[],'needs_input':False,'questions':[]})
        answer=json.loads(super().invoke(provider,role,effort,prompt,cwd,schema,**kwargs))
        answer['skills']=['ecc:error-handling']
        return json.dumps(answer)


class Workers(legacy.FakeWorkers):
    def __init__(self, root):
        super().__init__(root)
        self.reports = {}
        self.resumed = []
        self.notes = []
        self.checks = []

    def start(self, folder, stage, tools=None, *args, **kwargs):
        role=stage.get('role','implement')
        if role in ('task_review','final_review'):
            self.outcomes.insert(0,{'files':{}})
        result=super().start(folder,stage,tools,*args,**{k:v for k,v in kwargs.items()
                             if k in ('requires','cwd','grants','effort','job','since')})
        if result['status']=='started':
            self.started[-1]['call_id'] = result['call_id']
            report={**legacy.REPORT,'report_version':'2','role':role,'status':'done','questions':[]}
            if role in ('task_review','final_review'):
                package=json.loads(Path(stage['task'].split('Read evidence package: ',1)[1]
                                        .split(';',1)[0]).read_text())
                report.update(spec_verdict='pass',quality_verdict='pass',findings=[],
                              reviewed_base=package['base'],reviewed_head=package['head'])
            overrides = self.reports.get(role, [])
            if overrides:
                report.update(overrides.pop(0))
            self.status_by[result['call_id']]['report']=json.dumps(report)
            if role not in ('task_review','final_review') and self.checks:
                passed=self.checks.pop(0)
                after=self.status_by[result['call_id']]['after']
                self.status_by[result['call_id']].update(
                    harness_checks=[{'command':'true','exit_code':0 if passed else 1,'passed':passed,
                                     'timed_out':False,'seconds':0.0,'tail':'' if passed else 'failed'}],
                    checks_passed=passed,
                    check_provenance={'before':after,'after':after,'source_unchanged':True,
                                      'tree':Folder(folder).tree(after),'cwd':str(folder)})
        return result

    def resume(self, call_id, note='', **kwargs):
        self.resumed.append(call_id)
        self.notes.append(note)
        original=next(s for s in self.started if s.get('call_id')==call_id) if any(
            s.get('call_id')==call_id for s in self.started) else self.started[0]
        return self.start(original['folder'],kwargs.get('stage',original['stage']),
                          kwargs.get('tools',original['tools']),grants=kwargs.get('grants',[]),job=kwargs.get('job'))

    def read(self, call_id):
        return None, {}, self.status(call_id)


class SuperpowersEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name).resolve()
        self.cfg,self.repo,self.memory,_=integration_fixture(self.root)
        legacy.git(self.repo,'init','-q')
        self.cfg.standing_grants['paths']=[str(self.memory)]
        self.store=Store(self.root/'runtime')
        self.providers=Providers(lambda:1_900_000_000)
        self.workers=Workers(self.root/'workers')
        self.engine=Engine(self.cfg,self.store,self.providers,self.workers,lambda:1_900_000_000)
        self.spec=self.root/'approved-spec.md'
        self.spec.write_text('Create a greeting. Use existing tests; no Git publication.')
        legacy.isolated_host_configs(self, self.root)

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        self.temp.cleanup()

    def finish(self, job):
        for _ in range(40):
            self.engine.wake()
            job=self.store.get(job['id'])
            if job['status'] in ('completed','paused_input','paused_error','paused_review','paused_config'):
                return job
        self.fail('Workflow did not reach a stable outcome')

    def run_until_stage_accepted(self, job=None, rounds=60):
        """Wake until the first stage is accepted (or the job holds)."""
        job = job if job is not None else self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(rounds):
            self.engine.wake()
            current = self.store.get(job['id'])
            if (current['stage_index'] >= 1 or
                    current['status'] in ('completed','paused_input','paused_error','paused_review',
                                          'paused_config','paused_approval')):
                return current
        self.fail('First stage was not accepted')

    def decide_calls(self):
        return [c for c in self.providers.calls if c['schema'] is REVIEW_V2_SCHEMA]

    def decide_consults(self):
        return len(self.decide_calls())

    def answer_as_user(self, job_id, text='', spec=None):
        """answer() as the simulated human the fake Engine/Store stand in for.

        The production guard (workflow.answer) refuses answers from inside a
        worker job via AGENT_MANAGER_JOB — behaviour this suite must never
        weaken. The suite itself, though, runs inside a worker sandbox whose
        ambient identity the positive fixtures must not inherit: each call
        here lends the fixture an explicit human actor context for the
        duration of this one fake engine.answer() call only. patch.dict
        restores the ambient environment — worker identity included — the
        moment the call returns; nothing is cleared for the process, for
        spawned commands or for real harness calls."""
        with patch.dict(os.environ):
            os.environ.pop('AGENT_MANAGER_JOB', None)
            return self.engine.answer(job_id, text=text, spec=spec)

    @staticmethod
    def payload_of(call):
        return json.loads(call['prompt'].split('INPUT DATA:\n',1)[1])

    def test_full_workflow_dispatches_fresh_task_and_final_review(self):
        job=self.engine.add('greeting',self.repo,spec=self.spec)
        result=self.finish(job)
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual([s['stage']['role'] for s in self.workers.started],
                         ['implement','task_review','final_review'])
        self.assertIsNone(self.store.claim(self.repo))
        archive=json.loads((self.store.root/'stages'/job['id']/'001.json').read_text())
        self.assertEqual(archive['independent_review']['spec_verdict'],'pass')

    def test_manager_selected_ponytail_superpowers_and_ecc_reach_each_review(self):
        skills=['ponytail:ponytail-review','superpowers:verification-before-completion','ecc:change-impact']
        self.providers.selected_skills=skills
        job=self.engine.add('greeting',self.repo,spec=self.spec)
        result=self.finish(job)
        self.assertEqual(result['status'],'completed',result)
        self.assertTrue(all(s['stage']['skills']==skills for s in self.workers.started))
        archive=json.loads((self.store.root/'stages'/job['id']/'001.json').read_text())
        self.assertEqual(archive['stage']['skills'],skills)
        plan_input=json.loads(self.providers.calls[0]['prompt'].split('INPUT DATA:\n',1)[1])
        catalogue={s['id'] for s in plan_input['evidence']['worker_catalogue']}
        self.assertTrue(set(skills).issubset(catalogue))

    def test_missing_approved_spec_holds_without_model_calls(self):
        job=self.engine.add('greeting',self.repo)
        self.assertEqual(job['status'],'paused_input')
        self.assertEqual(self.providers.calls,[])
        self.assertEqual(self.providers.greetings,[])
        self.answer_as_user(job['id'], spec=self.spec)
        self.assertEqual(self.finish(job)['status'], 'completed')

    def test_main_edits_invalidate_the_independent_task_review(self):
        self.providers.edit_on_review='main-fix.txt'
        result=self.finish(self.engine.add('greeting',self.repo,spec=self.spec))
        self.assertEqual(result['status'],'completed',result)
        roles=[s['stage']['role'] for s in self.workers.started]
        self.assertEqual(roles.count('task_review'),2)

    def test_restart_keeps_pending_review_and_does_not_repeat_implementation(self):
        job=self.engine.add('greeting',self.repo,spec=self.spec)
        for _ in range(3):
            self.engine.wake()
        self.engine.timer.cancel()
        self.engine=Engine(self.cfg,self.store,self.providers,self.workers,lambda:1_900_000_000)
        result=self.finish(job)
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(sum(s['stage']['role']=='implement' for s in self.workers.started),1)

    def test_blocking_finding_resumes_implementer_even_when_manager_says_approve(self):
        self.workers.reports['task_review'] = [{'findings': [
            {'severity':'important','file':'greeting.txt','evidence':'missing detail','recommendation':'fix'}]}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(self.workers.resumed, [self.workers.started[0]['call_id']])
        self.assertEqual([s['stage']['role'] for s in self.workers.started],
                         ['implement','task_review','implement','task_review','final_review'])

    def test_final_findings_get_one_correction_wave_then_hold(self):
        self.workers.reports['final_review'] = [{'spec_verdict':'fail'}, {'quality_verdict':'fail'}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'paused_review', result)
        self.assertEqual(result['final_fix_count'], 1)
        self.assertEqual([s['stage']['role'] for s in self.workers.started],
                         ['implement','task_review','final_review','implement','final_review'])
        self.assertEqual(self.store.claim(self.repo), result['id'])

    def test_context_hold_requires_answer_and_resumes_original_conversation(self):
        self.workers.reports['implement'] = [{'status':'needs_context','complete':False,'questions':['Which greeting?']}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'paused_input', result)
        self.store.set_meta(f"control_{result['id']}", 'retry')
        self.engine.apply_controls()
        self.assertEqual(self.store.get(result['id'])['status'], 'paused_input')
        self.answer_as_user(result['id'], text='Use hello')
        self.assertEqual(self.finish(result)['status'], 'completed')
        self.assertEqual(self.workers.resumed, [self.workers.started[0]['call_id']])

    def test_reviewer_context_hold_dispatches_a_new_reviewer(self):
        self.workers.reports['task_review'] = [{'status':'needs_context','complete':False,'questions':['Expected format?']}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'paused_input', result)
        self.answer_as_user(result['id'], text='Plain text')
        self.assertEqual(self.finish(result)['status'], 'completed')
        self.assertEqual(self.workers.resumed, [])
        self.assertEqual(sum(s['stage']['role']=='task_review' for s in self.workers.started), 2)

    def test_a_worker_identity_cannot_answer_and_the_actor_context_is_restored(self):
        # The positive fixtures borrow a human actor context for their fake
        # answer() calls; the production guard itself is unchanged: a caller
        # with an explicit worker identity is still refused, the held job is
        # left exactly as it was, and the ambient caller environment — worker
        # identity included — is intact again after the positive helper.
        self.workers.reports['implement'] = [
            {'status':'needs_context','complete':False,'questions':['Which greeting?']}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'paused_input', result)
        with patch.dict(os.environ):
            os.environ['AGENT_MANAGER_JOB'] = 'ffffffffffff'      # an explicit worker caller
            with self.assertRaisesRegex(ValueError, 'Only the user may answer'):
                self.engine.answer(result['id'], text='Use hello')
        held = self.store.get(result['id'])
        self.assertEqual(held['status'], 'paused_input')
        self.assertEqual(held['questions'], ['Which greeting?'])
        self.assertNotIn('input_answers', held)
        ambient = dict(os.environ)
        self.answer_as_user(result['id'], text='Use hello')      # the human still can
        self.assertEqual(dict(os.environ), ambient)              # and nothing leaked out
        self.assertEqual(self.finish(result)['status'], 'completed')
        self.assertEqual(self.workers.resumed, [self.workers.started[0]['call_id']])

    def test_approval_request_cannot_be_bypassed_by_approve_verdict(self):
        request = {'kind':'write_outside','path':str(self.root / 'new-output'),'binary':'','package':'','reason':'export'}
        self.providers.reviews = [legacy.review(permission_requests=[request])]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(7):
            self.engine.wake()
        result = self.store.get(job['id'])
        self.assertEqual(result['status'], 'paused_approval', result)
        self.assertEqual(result['stage_index'], 0)

    def test_bad_memory_dir_pauses_the_job_without_an_approval(self):
        # Q2 (2026-11-05): the memory store is granted automatically, so a
        # start refusal about memory can only be a bad configuration: the job
        # pauses at paused_config with the reason and never creates an
        # approval request — there is no memory grant left to ask for.
        def bad_memory_dir(folder, stage, tools=None, requires=(), cwd=None, grants=(), **kwargs):
            return {'status': 'needs_setup',
                    'reason': 'Configured memory store cannot be a write grant: '
                              'Writable grant is too broad: ' + str(Path.home())}
        self.cfg.standing_grants['paths'] = []
        with patch.object(self.workers, 'start', side_effect=bad_memory_dir):
            job = self.engine.add('greeting', self.repo, spec=self.spec)
            self.engine.wake()
            self.engine.wake()
        held = self.store.get(job['id'])
        self.assertEqual(held['status'], 'paused_config', held)
        self.assertIn('memory', held['pause_reason'])
        self.assertEqual(self.store.approvals(job_id=job['id']), [])
        self.assertEqual(self.workers.started, [])

    def test_failed_reviewer_retries_review_without_repeating_implementation(self):
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(4):
            self.engine.wake()
        review_call = self.store.get(job['id'])['worker_call']
        self.workers.status_by[review_call].update(state='failed',failure={'kind':'exhausted','message':'quota','reset_at':1_900_000_100})
        self.engine.wake()
        self.assertEqual(self.store.get(job['id'])['phase'], 'task_review')
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual([s['stage']['role'] for s in self.workers.started],
                         ['implement','task_review','task_review','final_review'])

    def test_manager_failover_reuses_pinned_workflow_prompt(self):
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        self.engine.wake()
        pinned = self.store.get(job['id'])['manager_integrations']
        source = Path(self.cfg.integration_sources['superpowers'])/'skills/using-superpowers/SKILL.md'
        source.write_text('changed upstream bootstrap')
        self.providers.blocked['claude'] = True
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['manager_integrations'], pinned)
        self.assertTrue(all('PONYTAIL MODE ACTIVE' in c['prompt'] for c in self.providers.calls))
        self.assertTrue(all('changed upstream bootstrap' not in c['prompt'] for c in self.providers.calls))
        self.assertEqual(result['answered_by']['provider'], 'codex')

    # -- Task 4: headless automatic fixes ---------------------------------

    def test_failed_checks_auto_resume_without_manager(self):
        self.workers.checks = [False, True]
        result = self.run_until_stage_accepted()
        self.assertEqual(len(self.workers.resumed), 1)
        self.assertIn('Do not weaken', self.workers.notes[0])
        self.assertIn('$ true (exit 1)', self.workers.notes[0])
        self.assertEqual(self.decide_consults(), 1)          # only the final green decision
        fixes = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT data FROM events WHERE kind='auto_fix' ORDER BY id")]
        self.assertEqual(fixes, [{'job_id': result['id'], 'round': 1, 'reason': 'checks'}])

    def test_blocking_review_auto_resume_without_manager(self):
        self.workers.reports['task_review'] = [blocking_review()]
        self.run_until_stage_accepted()
        self.assertEqual((len(self.workers.resumed), self.decide_consults()), (1, 1))
        self.assertIn('An independent reviewer blocked this work', self.workers.notes[0])
        self.assertIn('a.py', self.workers.notes[0])

    def test_outer_host_only_review_failures_go_to_the_manager_not_the_worker(self):
        # Issue 035: a task review blocked only by checks the worker's sandbox
        # can never run is never auto-fed back — it reaches the manager's
        # decision with the checks listed, and no auto-fix round or history
        # entry counts it as a fed-back failure. The strict review gate still
        # cannot approve a failed check, so the fake manager's approve verdict
        # becomes one ordinary revise round: the implementer is resumed with
        # the manager's feedback (not the auto review note), the fresh review
        # passes, and only then is the stage accepted.
        self.workers.reports['task_review'] = [{'checks': [
            {'command': 'python3 -m unittest tests.test_worker', 'passed': False,
             'evidence': OUTER_HOST_EVIDENCE}]}]
        result = self.run_until_stage_accepted()
        self.assertEqual(result['stage_index'], 1)      # accepted, after the manager's revise round
        self.assertEqual(result.get('auto_fixes', 0), 0)  # no automatic round consumed
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM events WHERE kind='auto_fix'").fetchone()[0], 0)
        self.assertNotIn('An independent reviewer blocked this work',
                         ''.join(self.workers.notes))       # the resume note is the manager's feedback
        evidence = self.payload_of(self.decide_calls()[0])['evidence']
        self.assertEqual([check['command'] for check in evidence['outer_host_checks']],
                         ['python3 -m unittest tests.test_worker'])
        self.assertNotIn('auto_fix_history', evidence)     # not counted as a fed-back failure

    def test_auto_fix_budget_then_manager(self):
        self.workers.reports['task_review'] = [blocking_review() for _ in range(3)]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        first = None
        for _ in range(60):
            self.engine.wake()
            if self.decide_calls():
                first = self.decide_calls()[0]
                break
        self.assertIsNotNone(first)
        self.assertEqual(len(self.workers.resumed), 2)      # exactly the two automatic rounds
        evidence = self.payload_of(first)['evidence']
        self.assertEqual(len(evidence['auto_fix_history']), 2)
        self.assertEqual([entry['reason'] for entry in evidence['auto_fix_history']], ['review', 'review'])
        self.assertEqual([entry['round'] for entry in evidence['auto_fix_history']], [1, 2])

    def test_final_review_never_auto_fixes(self):
        self.workers.reports['final_review'] = [blocking_review()]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        self.assertGreaterEqual(self.decide_consults(), 1)
        self.assertEqual(self.workers.resumed, [])          # no automatic resume from the final review

    def test_auto_fixes_reset_on_accept(self):
        stage = {**legacy.STAGE, 'role': 'implement', 'skills': ['ecc:error-handling'], 'checks': ['true']}
        self.providers.plan_stages = [[stage, {**stage, 'title': 'Second greeting'}]]
        self.workers.checks = [False, True, False, True]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.workers.resumed), 2)      # one automatic fix per stage
        evidence = self.payload_of(self.decide_calls()[1])['evidence']
        self.assertEqual(len(evidence['auto_fix_history']), 1)  # stage 2 got a full budget again

    def test_checks_reach_the_worker_payload(self):
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        self.engine.wake()
        self.engine.wake()
        self.assertEqual(self.workers.started[0]['stage'].get('checks'), ['true'])

    def test_decide_evidence_has_harness_checks(self):
        self.workers.checks = [True]
        self.run_until_stage_accepted()
        evidence = self.payload_of(self.decide_calls()[0])['evidence']
        self.assertTrue(evidence['harness_checks'][0]['passed'])

    def test_job_completion_commits_the_docs_repository(self):
        # Item 2: the superpowers final-review completion runs the same docs
        # commit as the stage path, with the job id in the message.
        Folder(self.repo).exclude_drafts()
        docs = self.repo / '.docs' / 'plans'
        docs.mkdir(parents=True)
        (docs / 'note.md').write_text('plan\n')
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        self.assertIn(result['id'], legacy.git(self.repo / '.docs', 'log', '-1', '--format=%s'))

    def test_a_spec_under_docs_specs_reaches_the_review_package(self):
        # Item 2 / issue 007: .docs is excluded from every snapshot and diff,
        # so a specification kept there must travel inside the evidence
        # package itself (read at intake by SuperpowersWorkflow.read_spec).
        Folder(self.repo).exclude_drafts()
        specs = self.repo / '.docs' / 'specs'
        specs.mkdir(parents=True)
        spec = specs / 'greeting-spec.md'
        spec.write_text('Create a greeting. The .docs specification under test.')
        result = self.finish(self.engine.add('greeting', self.repo, spec=spec))
        self.assertEqual(result['status'], 'completed', result)
        packages = list((self.store.root / 'review-packages' / result['id']).glob('*.json'))
        self.assertTrue(packages)
        for path in packages:
            package = json.loads(path.read_text())
            self.assertEqual(package['approved_spec']['path'], str(spec))
            self.assertIn('The .docs specification under test.', package['approved_spec']['text'])
            # the spec file itself never entered the reviewed snapshots
            listing = legacy.git(self.repo, 'ls-tree', '-r', '--name-only', package['head'])
            self.assertNotIn('.docs', listing)

    def test_review_package_flags_check_edits(self):
        self.workers.checks = [True]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        packages = list((self.store.root / 'review-packages' / result['id']).glob('*.json'))
        self.assertTrue(packages)
        package = json.loads(packages[0].read_text())
        self.assertIn('harness_checks', package)
        self.assertTrue(package['harness_checks'][0]['passed'])
        self.assertIn('Treat edits that weaken tests or the stage checks as findings',
                      json.dumps(package))

    def packages_of(self, job_id, title=None):
        """The job's written review packages, optionally filtered by stage title."""
        found = []
        for path in sorted((self.store.root / 'review-packages' / job_id).glob('*.json')):
            package = json.loads(path.read_text())
            if title is None or package['task']['title'] == title:
                found.append((path, package))
        return found

    def test_review_packages_carry_execution_evidence_and_patch_sibling(self):
        # Recovery Task 2: every review package (task and final) carries the
        # controller's own check results with their provenance, and a
        # plain-text patch sibling holding the exact base/head diff.
        self.workers.checks = [True]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        packages = list((self.store.root / 'review-packages' / result['id']).glob('*.json'))
        self.assertEqual(len(packages), 2)   # one task review, one final review
        reviewer_tasks = [s['stage']['task'] for s in self.workers.started
                          if s['stage']['role'] in ('task_review', 'final_review')]
        self.assertEqual(len(reviewer_tasks), 2)
        for path in packages:
            package = json.loads(path.read_text())
            evidence = package['execution_evidence']
            self.assertEqual(len(evidence), 1, package.get('task'))
            entry = evidence[0]
            self.assertEqual(entry['harness_checks'],
                             [{'command': 'true', 'exit_code': 0, 'passed': True,
                               'timed_out': False, 'seconds': 0.0, 'tail': ''}])
            self.assertIs(entry['checks_passed'], True)
            self.assertEqual(sorted(entry['check_provenance']),
                             ['after', 'before', 'cwd', 'source_unchanged', 'tree'])
            self.assertTrue(entry['check_provenance']['source_unchanged'])
            self.assertTrue(entry['applies_to_review_head'])
            self.assertEqual(entry['applicability'], 'current')
            self.assertIn('applies_to_review_head', package['execution_evidence_note'])
            # the plain-text sibling carries the exact diff, byte for byte
            patch = Path(package['diff_path'])
            self.assertEqual(patch, path.with_suffix('.patch'))
            self.assertEqual(patch.read_text(), package['diff'])
            self.assertEqual(patch.read_text(),
                             Folder(self.repo).diff(package['base'], package['head']))
            # the reviewer is told both file paths in the assignment itself
            self.assertTrue(any(str(path) in task and str(patch) in task
                                for task in reviewer_tasks),
                            [str(path), reviewer_tasks])
            # a bounded read meets the metadata and the patch pointer before
            # the large inline diff
            text = path.read_text()
            self.assertLess(text.index('"diff_path"'), text.index('"diff":'))

    def test_main_agent_edit_after_checks_invalidates_applicability(self):
        # Recovery Task 2: the checks ran on the implementer's tree; a
        # main-agent edit before the review means those results cannot prove
        # the reviewed candidate. The results stay recorded, the claim to the
        # current tree does not.
        self.workers.checks = [True]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(30):
            self.engine.wake()
            current = self.store.get(job['id'])
            if current['phase'] == 'task_review' and not current.get('worker_call'):
                break
        (self.repo / 'main-edit.txt').write_text('manager edit\n')
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        (path, package), = self.packages_of(result['id'], 'Implement greeting')
        entry = package['execution_evidence'][0]
        self.assertIs(entry['checks_passed'], True)          # the result itself is preserved
        self.assertTrue(package['harness_checks'][0]['passed'])
        self.assertFalse(entry['applies_to_review_head'])
        self.assertEqual(entry['applicability'], 'historical')

    def test_final_review_labels_earlier_stage_evidence_historical(self):
        # Recovery Task 2: a cumulative final review must not pretend the last
        # stage's checks cover previous stages: every stage's evidence keeps
        # its own tree, and only the candidate's tree counts as current.
        stage = {**legacy.STAGE, 'role': 'implement', 'skills': ['ecc:error-handling'], 'checks': ['true']}
        self.providers.plan_stages = [[stage, {**stage, 'title': 'Second greeting'}]]
        self.workers.checks = [True, True]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(60):
            self.engine.wake()
            current = self.store.get(job['id'])
            if current['stage_index'] == 1 and current['phase'] == 'worker':
                break
        self.workers.outcomes.append({'files': {'second.txt': 'stage two\n'}})
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        (path, package), = self.packages_of(result['id'], 'Final cumulative review')
        entries = package['execution_evidence']
        self.assertEqual(len(entries), 2)
        self.assertEqual([entry['applicability'] for entry in entries], ['historical', 'current'])
        self.assertEqual([entry['applies_to_review_head'] for entry in entries], [False, True])
        self.assertTrue(all(entry['checks_passed'] for entry in entries))
        # the per-stage task reviews saw only their own stage's calls
        stage_packages = self.packages_of(result['id'], 'Implement greeting')
        self.assertEqual([len(package['execution_evidence']) for _, package in stage_packages], [1])

    def test_missing_provenance_stays_unknown_never_success(self):
        # Recovery Task 2: a call without recorded provenance (a call from
        # before the field existed) is never presented as proof for the
        # current tree: its results stay, its applicability does not.
        self.workers.checks = [True]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        self.engine.wake()   # plan
        self.engine.wake()   # dispatch the implementer
        call = self.store.get(job['id'])['worker_call']
        self.workers.status_by[call].pop('check_provenance', None)   # a pre-Task-2 call
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        (path, package), = self.packages_of(result['id'], 'Implement greeting')
        entry = package['execution_evidence'][0]
        self.assertEqual(entry['call_id'], call)
        self.assertIsNone(entry['check_provenance'])
        self.assertTrue(entry['checks_passed'])
        self.assertFalse(entry['applies_to_review_head'])
        self.assertEqual(entry['applicability'], 'unknown')

    def test_restart_keeps_auto_fix_count(self):
        self.workers.checks = [False, True]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(3):
            self.engine.wake()
        self.assertEqual(self.store.get(job['id']).get('auto_fixes'), 1)
        self.engine.timer.cancel()
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers, lambda: 1_900_000_000)
        self.assertEqual(self.store.get(job['id']).get('auto_fixes'), 1)
        result = self.finish(job)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.workers.resumed), 1)      # no extra round after the restart

    def test_reviewer_needs_context_never_consumes_fix_rounds(self):
        self.workers.reports['task_review'] = [
            {'status': 'needs_context', 'complete': False, 'questions': ['Expected format?']}]
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'paused_input', result)
        self.assertEqual(self.workers.resumed, [])
        self.assertEqual(self.store.get(result['id']).get('auto_fixes', 0), 0)
        self.answer_as_user(result['id'], text='Plain text')
        self.assertEqual(self.finish(result)['status'], 'completed')
        self.assertEqual(self.workers.resumed, [])          # the hold never consumed a round
        self.assertEqual(self.store.get(result['id']).get('auto_fixes', 0), 0)

    def test_final_fix_failed_checks_never_consume_a_round(self):
        # A final-correction wave whose controller checks fail (reachable once
        # final-fix stages carry checks) must reach the manager's final review,
        # never the ordinary worker loop (stage_index == len(stages)).
        self.workers.reports['final_review'] = [blocking_review(), blocking_review()]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(30):
            self.engine.wake()
            if self.store.get(job['id'])['phase'] == 'final_fix':
                break
        current = self.store.get(job['id'])
        self.assertEqual(current['phase'], 'final_fix', current['status'])
        self.assertEqual(current['stage_index'], len(current['stages']))
        self.workers.checks = [False]                      # the final wave's checks fail
        self.engine.wake()                                  # dispatch the correction call
        self.engine.wake()                                  # collect it
        current = self.store.get(job['id'])
        self.assertEqual(current['phase'], 'final_review')  # not 'worker'
        self.assertEqual(current.get('auto_fixes', 0), 0)   # no automatic round
        self.assertEqual(self.workers.resumed, [])          # no ordinary stage dispatch
        self.assertIsNone(current['worker_call'])
        self.assertFalse(current['harness_checks'][0]['passed'])   # recorded, not acted on
        # The one-wave final-correction rule still holds: the second blocking
        # final review reaches the manager and the job holds, not another wave.
        result = self.finish(current)
        self.assertEqual(result['status'], 'paused_review', result)
        self.assertEqual(result['final_fix_count'], 1)
        self.assertEqual(sum(s['stage']['role'] == 'implement' for s in self.workers.started), 2)

    def test_interrupted_implementer_repair_holds_the_job_for_the_manager(self):
        # Recovery Task 1: a call whose one report repair was attempted without
        # a valid report — here the process was lost mid-repair — must not be
        # continued as implementation or re-dispatched: only the manager decides.
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        self.engine.wake()  # plan
        self.engine.wake()  # dispatch the implementer
        call = self.store.get(job['id'])['worker_call']
        self.workers.status_by[call].update(
            state='lost', session='/kept/session.jsonl',
            failure={'kind': 'lost', 'message': 'The worker runner exited without recording a result',
                     'reset_at': None},
            report_repair={'attempted': True, 'succeeded': False, 'validation_error': 'Expecting value',
                           'session': '/kept/session.jsonl', 'before_tree': 't1', 'after_tree': None})
        result = self.finish(job)
        self.assertEqual(result['status'], 'paused_error', result['status'])
        self.assertIn('report repair', result['pause_reason'])
        self.assertIsNone(result.get('resume_call'))
        self.assertIsNone(result.get('worker_call'))
        self.assertEqual(sum(s['stage']['role'] == 'implement' for s in self.workers.started), 1)
        self.assertEqual(self.workers.resumed, [])

    def test_interrupted_reviewer_repair_holds_the_review_for_the_manager(self):
        # The reviewer's report gets the same one repair; an interrupted one
        # never silently re-dispatches a fresh reviewer conversation.
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(4):
            self.engine.wake()
        review_call = self.store.get(job['id'])['worker_call']
        self.workers.status_by[review_call].update(
            state='failed',
            failure={'kind': 'lost', 'reset_at': None,
                     'message': 'The worker runner exited without recording a result'},
            report_repair={'attempted': True, 'succeeded': False, 'validation_error': 'Expecting value',
                           'session': '/kept/session.jsonl', 'before_tree': 't1', 'after_tree': 't1'})
        result = self.finish(job)
        self.assertEqual(result['status'], 'paused_error', result['status'])
        self.assertIn('report repair', result['pause_reason'])
        self.assertEqual(sum(s['stage']['role'] == 'task_review' for s in self.workers.started), 1)
        self.assertEqual(sum(s['stage']['role'] == 'implement' for s in self.workers.started), 1)

    def test_quota_during_implementer_repair_keeps_the_usage_hold(self):
        # Recovery Task 1: a quota failure during the repair keeps its distinct
        # usage hold (with its reset); the marker only forbids replaying the
        # repair or continuing as implementation once the account is back.
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        self.engine.wake()  # plan
        self.engine.wake()  # dispatch the implementer
        call = self.store.get(job['id'])['worker_call']
        self.workers.status_by[call].update(
            state='failed', session='/kept/session.jsonl',
            failure={'kind': 'exhausted', 'message': 'rate limit exceeded',
                     'reset_at': 1_900_000_300},
            report_repair={'attempted': True, 'succeeded': False, 'validation_error': 'quota mid-repair',
                           'session': '/kept/session.jsonl', 'before_tree': 't1', 'after_tree': 't1'})
        self.engine.wake()
        held = self.store.get(job['id'])
        self.assertEqual(held['status'], 'paused_usage', held['status'])
        self.assertEqual(held['paused_provider'], 'zai')
        self.assertEqual(held['resume_at'], 1_900_000_300)

    def test_mid_review_tree_change_refreshes_review_without_consuming_a_round(self):
        # A user/main edit between the review candidate and a blocking report
        # refreshes the independent review; it must not spend an auto-fix round
        # on feedback about the stale reviewed tree (harness_issues/020 probe 2).
        self.workers.reports['task_review'] = [blocking_review()]
        job = self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(30):
            self.engine.wake()
            current = self.store.get(job['id'])
            if current['phase'] == 'task_review' and current.get('worker_call'):
                break                                       # the reviewer call is running
        self.assertTrue(current.get('review_candidate'))
        (self.repo / 'user-work.txt').write_text('main edit\n')
        self.engine.wake()                                  # collect the blocking review
        current = self.store.get(job['id'])
        self.assertEqual(current['phase'], 'task_review')   # fresh review, not 'worker'
        self.assertEqual(current.get('auto_fixes', 0), 0)
        self.assertEqual(self.workers.resumed, [])          # no resume on stale feedback
        self.assertTrue((self.repo / 'user-work.txt').exists())   # the edit is kept
        self.assertIsNone(current.get('worker_call'))
        result = self.finish(job)                           # the refreshed review passes
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(sum(s['stage']['role'] == 'task_review' for s in self.workers.started), 2)
        self.assertEqual(self.workers.resumed, [])


class ClassifyFailedChecksTests(unittest.TestCase):
    """Issue 035 correction: the outer-host marker is a prefix, not an exact
    string. Half of today's real reviewer reports (0cefd5887fc0, af8ff8222690,
    d56b9b2f503a) write the evidence as the marker followed by an explanation,
    and exact equality would feed exactly those back to a worker who cannot
    run them."""

    def report_with(self, *evidences):
        return {'complete': True, 'spec_verdict': 'pass', 'quality_verdict': 'pass',
                'findings': [],
                'checks': [{'command': f'check {index}', 'passed': False, 'evidence': evidence}
                           for index, evidence in enumerate(evidences)]}

    def test_marker_prefix_is_outer_host_and_a_later_mention_is_not(self):
        # the exact marker
        outer, actionable = SuperpowersWorkflow.classify_failed_checks(
            self.report_with(OUTER_HOST_EVIDENCE))
        self.assertEqual([check['command'] for check in outer], ['check 0'])
        self.assertEqual(actionable, [])
        # the marker followed by an explanation — the form real reviewers write
        outer, actionable = SuperpowersWorkflow.classify_failed_checks(
            self.report_with(OUTER_HOST_EVIDENCE + ' — the 7 detached-runner tests skip'))
        self.assertEqual([check['command'] for check in outer], ['check 0'])
        self.assertEqual(actionable, [])
        # leading whitespace before the marker still counts
        outer, actionable = SuperpowersWorkflow.classify_failed_checks(
            self.report_with('  \n' + OUTER_HOST_EVIDENCE))
        self.assertEqual([check['command'] for check in outer], ['check 0'])
        self.assertEqual(actionable, [])
        # a real failure that merely mentions the phrase stays a real failure
        outer, actionable = SuperpowersWorkflow.classify_failed_checks(
            self.report_with('exit 1: 2 failed; a skip would say "'
                             + OUTER_HOST_EVIDENCE + '" but this check ran'))
        self.assertEqual(outer, [])
        self.assertEqual([check['command'] for check in actionable], ['check 0'])


class ReviewPackageWriterTests(unittest.TestCase):
    """Recovery Task 2: the shared review-package writer both review paths
    use — plain-text patch sibling, exact diff, metadata ordering and the
    safety of the paths it may write."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve() / 'review-packages' / 'job'

    def write(self, ident='a' * 32, **package):
        package.setdefault('diff', 'diff --git a/greeting.txt b/greeting.txt\n+hello\n')
        package.setdefault('base', 'b' * 40)
        package.setdefault('head', 'h' * 40)
        return write_review_package(self.directory, ident, package)

    def written(self):
        return sorted(path.name for path in self.directory.glob('*')) if self.directory.exists() else []

    def test_patch_sibling_holds_the_exact_diff_and_is_pointed_at_first(self):
        path = self.write()
        patch = self.directory / ('a' * 32 + '.patch')
        self.assertEqual(path, self.directory / ('a' * 32 + '.json'))
        self.assertEqual(patch.read_text(), 'diff --git a/greeting.txt b/greeting.txt\n+hello\n')
        package = json.loads(path.read_text())
        self.assertEqual(package['diff_path'], str(patch))
        self.assertEqual(package['diff'], patch.read_text())
        text = path.read_text()
        self.assertLess(text.index('"base"'), text.index('"diff"'))
        self.assertLess(text.index('"diff_path"'), text.index('"diff"'))

    def test_unsafe_idents_and_untrusted_fields_cannot_steer_the_patch(self):
        for ident in ('', '.', '..', '../escape', 'a/b', '/abs', 'a\\b', 'a b', 'x' * 200, None):
            with self.assertRaises(ValueError, msg=repr(ident)):
                self.write(ident)
        self.assertEqual(self.written(), [])
        # a package-supplied diff_path is controller-owned, never trusted
        path = self.write('safe0123', diff_path='/etc/passwd')
        package = json.loads(path.read_text())
        self.assertEqual(Path(package['diff_path']), self.directory / 'safe0123.patch')
        self.assertEqual(self.written(), ['safe0123.json', 'safe0123.patch'])

    def test_symlinked_targets_are_refused(self):
        outside = Path(self.temp.name) / 'outside.patch'
        outside.write_text('evil\n')
        self.directory.mkdir(parents=True)
        (self.directory / 'evil.patch').symlink_to(outside)
        with self.assertRaises(ValueError):
            self.write('evil')
        self.assertEqual(self.written(), ['evil.patch'])   # nothing written through the link

    def test_oversize_or_missing_diff_is_refused_not_truncated(self):
        with self.assertRaises(ValueError):
            self.write(diff='x' * 400001)
        with self.assertRaises(ValueError):
            self.write(diff=None)
        with self.assertRaises(ValueError):
            write_review_package(self.directory, 'a' * 32, {'base': 'b', 'head': 'h'})
        self.assertEqual(self.written(), [])
        # an empty diff is legitimate: a stage that changed nothing is
        # reviewed with exactly that (empty) evidence, not refused
        path = self.write('b' * 32, diff='')
        self.assertEqual((self.directory / ('b' * 32 + '.patch')).read_text(), '')
        self.assertEqual(json.loads(path.read_text())['diff'], '')


class OcrWorkflowTests(unittest.TestCase):
    """Task 8b: headless task and cumulative reviews on the OCR backend.

    The same world as SuperpowersEngineTests (fake manager providers, fake
    implementer workers), with the REAL OCR review recorder beside them —
    8a's fake `ocr` binary, still no LLM call — so the whole dispatch →
    review → decision path runs with no Pi reviewer call.
    """

    def setUp(self):
        from test_ocr_reviewer import FIXTURES, install_fake_ocr
        self.ocr_fixtures = FIXTURES
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        legacy.git(self.repo, 'init', '-q')
        self.cfg.standing_grants['paths'] = [str(self.memory)]
        self.cfg.review_backend = 'ocr'
        self.cfg.scratch_dir = str(self.root / 'scratch')
        self.cfg.ocr_bin = str(install_fake_ocr(self.root / 'bin-ocr',
                                                preview=['greeting.txt']))
        self.store = Store(self.root / 'runtime')
        self.addCleanup(self.store.db.close)
        self.providers = Providers(lambda: 1_900_000_000)
        self.workers = Workers(self.root / 'workers')
        self.home = self.root / 'home'
        self.home.mkdir(exist_ok=True)
        # the real recorder for the synchronous OCR reviews
        self.workers.ocr_review = WorkerCalls(self.cfg, self.store, self.home).ocr_review
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                             lambda: 1_900_000_000)
        self.addCleanup(lambda: self.engine.timer and self.engine.timer.cancel())
        self.spec = self.root / 'approved-spec.md'
        self.spec.write_text('Create a greeting. Use existing tests; no Git publication.')
        legacy.isolated_host_configs(self, self.root)

    def finish(self, job):
        for _ in range(60):
            self.engine.wake()
            job = self.store.get(job['id'])
            if job['status'] in ('completed', 'paused_input', 'paused_error', 'paused_review',
                                 'paused_config', 'paused_approval'):
                return job
        self.fail('Workflow did not reach a stable outcome')

    def run_until_stage_accepted(self, job=None, rounds=60):
        job = job if job is not None else self.engine.add('greeting', self.repo, spec=self.spec)
        for _ in range(rounds):
            self.engine.wake()
            current = self.store.get(job['id'])
            if (current['stage_index'] >= 1 or
                    current['status'] in ('completed', 'paused_input', 'paused_error',
                                          'paused_review', 'paused_config', 'paused_approval')):
                return current
        self.fail('First stage was not accepted')

    def decide_calls(self):
        return [c for c in self.providers.calls if c['schema'] is REVIEW_V2_SCHEMA]

    @staticmethod
    def payload_of(call):
        return json.loads(call['prompt'].split('INPUT DATA:\n', 1)[1])

    def serve(self, result):
        """Point the fake binary at another recorded result document."""
        (self.root / 'bin-ocr' / 'result.json').write_text(
            (self.ocr_fixtures / result).read_text())

    def review_record(self, review_id):
        return json.loads((self.store.root / 'calls' / review_id / 'status.json')
                          .read_text())['report']

    def test_task_and_final_reviews_run_ocr_with_no_pi_reviewer_call(self):
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        # No Pi reviewer call exists anywhere: only the implementer started.
        self.assertEqual([s['stage']['role'] for s in self.workers.started], ['implement'])
        self.assertEqual(result['review_backend'], 'ocr')
        self.assertEqual(result['independent_review']['backend'], 'ocr')
        self.assertTrue(result['independent_review']['complete'])
        archive = json.loads((self.store.root / 'stages' / result['id'] / '001.json').read_text())
        self.assertEqual(archive['independent_review']['backend'], 'ocr')
        self.assertEqual(archive['review_backend'], 'ocr')
        # the task review is archived with the stage; the final cumulative
        # review follows acceptance (which resets the per-stage list)
        self.assertEqual(len(archive['review_calls']), 1)
        self.assertEqual(len(result['review_calls']), 1)
        self.assertNotIn(result['review_calls'][0], archive['review_calls'])
        task_review = json.loads(self.review_record(archive['review_calls'][0]))
        self.assertEqual(task_review['quality_verdict'], 'pass')
        self.assertEqual(task_review['coverage']['complete'], True)
        # the OCR artifacts landed beside the job's review packages
        artifacts = sorted((self.store.root / 'review-packages' / result['id'])
                           .glob('*.ocr-result.json'))
        self.assertEqual(len(artifacts), 2)

    def test_the_main_decision_records_specification_acceptance(self):
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertEqual(result['status'], 'completed', result)
        acceptance = result['specification_acceptance']
        self.assertEqual(acceptance['recorded_by'], 'main_decision')
        self.assertEqual(acceptance['backend'], 'ocr')
        final_review = json.loads(self.review_record(result['review_calls'][-1]))
        self.assertEqual(acceptance['reviewed_tree'], final_review['reviewed_tree'])
        self.assertEqual(acceptance['review'], result['review_calls'][-1])
        # the decision was told spec acceptance is the manager's to record
        evidence = self.payload_of(self.decide_calls()[-1])['evidence']
        self.assertIn('specification_acceptance', evidence)
        self.assertIn('never decides it', evidence['specification_acceptance'])

    def test_a_job_whose_ocr_review_is_incomplete_is_refused(self):
        self.serve('result_unknown_coverage.json')
        result = self.finish(self.engine.add('greeting', self.repo, spec=self.spec))
        self.assertNotEqual(result['status'], 'completed', result)
        self.assertEqual(result['status'], 'paused_review', result['status'])
        # the main decision received the incomplete review and could not approve
        evidence = self.payload_of(self.decide_calls()[0])['evidence']
        self.assertIs(evidence['independent_review']['complete'], False)
        self.assertNotIn('specification_acceptance', result)  # never recorded

    def test_blocking_ocr_findings_feed_back_to_the_implementer(self):
        self.serve('result_with_findings.json')
        real_resume = self.workers.resume

        def serve_clean_after_the_first_round(call_id, note='', **kwargs):
            self.serve('result_complete.json')
            return real_resume(call_id, note, **kwargs)

        self.workers.resume = serve_clean_after_the_first_round
        result = self.run_until_stage_accepted()
        self.assertEqual(result['stage_index'], 1)
        self.assertEqual(len(self.workers.resumed), 1)
        self.assertIn('[critical] app.py:3', self.workers.notes[0])
        self.assertIn('Do not weaken', self.workers.notes[0])
        archive = json.loads((self.store.root / 'stages' / result['id'] / '001.json').read_text())
        self.assertEqual(archive['specification_acceptance']['backend'], 'ocr')
