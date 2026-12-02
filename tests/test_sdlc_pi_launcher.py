"""The bundled Pi launcher adapter, driven through sdlc.py step and its own CLI with a fake Pi."""
import json
import os
import subprocess
import time
from pathlib import Path

from test_sdlc_stage import StageBase, PYTHON
from tinkery_fixture import TINKERY, confirmed, command, provisional, DEFAULT


# A stand-in for Pi: records argv, writes session files the way Pi does, and answers
# on --model unless told to drift. Without --model it would use FAKE_PI_DEFAULT.
FAKE_PI = '''#!{python}
import json, os, sys, time, uuid
from pathlib import Path
argv = sys.argv[1:]
with open(os.environ['FAKE_PI_LOG'], 'a') as log:
    log.write(json.dumps({{'argv': argv, 'step_session': os.environ.get('TINK_SDLC_STEP_SESSION')}}) + '\\n')
Path(os.environ['FAKE_PI_LOG'] + '.pid').write_text(str(os.getpid()))
def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None
if os.environ.get('FAKE_PI_EXIT'):
    raise SystemExit(int(os.environ['FAKE_PI_EXIT']))
model = flag('--model') or os.environ['FAKE_PI_DEFAULT']
provider, model_id = model.split('/', 1)
answer = os.environ.get('FAKE_PI_ANSWER', model)
def entry(kind, parent, **fields):
    return {{'type': kind, 'id': uuid.uuid4().hex[:8], 'parentId': parent,
             'timestamp': '2026-10-24T00:00:00.000Z', **fields}}
def message(parent, role, **fields):
    return entry('message', parent, message={{'role': role, 'content': 'TEST', **fields}})
if '--session-id' in argv:
    path = Path(flag('--session-dir')) / ('2026-10-24T00-00-00-000Z_' + flag('--session-id') + '.jsonl')
    rows = [{{'type': 'session', 'version': 3, 'id': flag('--session-id'), 'cwd': os.getcwd()}}]
    rows.append(entry('model_change', None, provider=provider, modelId=model_id))
    rows.append(entry('thinking_level_change', rows[-1]['id'], thinkingLevel=flag('--thinking') or 'medium'))
else:
    path = Path(flag('--session'))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows.append(entry('session_info', rows[-1]['id'], name='TEST'))
rows.append(message(rows[-1]['id'], 'user'))
answered = [message(rows[-1]['id'], 'assistant', provider=answer.split('/')[0], model=answer.split('/', 1)[1],
                    stopReason='toolUse' if os.environ.get('FAKE_PI_PAUSED') else 'stop')]
if os.environ.get('FAKE_PI_PAUSED'):
    # Stopped after a tool ran, before the closing answer: the shape of a paused run.
    answered.append(message(answered[-1]['id'], 'toolResult', toolName='write'))
if os.environ.get('FAKE_PI_PROOF'):
    import subprocess
    Path('game.js').write_text('TEST game')
    subprocess.run(['git', 'add', 'game.js'], check=True)
    subprocess.run(['git', '-c', 'user.name=TEST', '-c', 'user.email=test@example.test',
                    'commit', '-qm', 'TEST candidate'], check=True)
    Path('style.css').write_text('TEST local edit')
    answered[0]['message'].update(stopReason='toolUse', content=[
        {{'type': 'toolCall', 'name': 'bash', 'id': 'TEST-check',
          'arguments': {{'command': 'node tests/game.mjs'}}}}])
    answered.append(message(answered[-1]['id'], 'toolResult', toolName='bash', toolCallId='TEST-check',
                            isError=False, content=[{{'type': 'text', 'text': 'PASS TEST browser check'}}]))
path.write_text(''.join(json.dumps(r) + '\\n' for r in rows))
time.sleep(float(os.environ.get('FAKE_PI_THINK', '0.3')))
with path.open('a') as stream:
    stream.write(''.join(json.dumps(r) + '\\n' for r in answered))
if os.environ.get('FAKE_PI_CHILD'):
    # A background child, like a dev server the worker started; it shares Pi's process group.
    import subprocess
    Path(os.environ['FAKE_PI_CHILD']).write_text(str(subprocess.Popen(['sleep', '60']).pid))
for _ in range(int(os.environ.get('FAKE_PI_MORE', '0'))):
    # A tool loop: one more response each interval, as long as nothing stops it.
    time.sleep(1)
    answered = [message(answered[-1]['id'], 'assistant', provider=answer.split('/')[0],
                        model=answer.split('/', 1)[1], stopReason='toolUse')]
    with path.open('a') as stream:
        stream.write(json.dumps(answered[0]) + '\\n')
time.sleep(float(os.environ.get('FAKE_PI_LINGER', '0')))
'''

PIN = 'test-provider/pinned-v1:low'


class PiLauncherTests(StageBase):
    def setUp(self):
        super().setUp()
        self.new_run('r')
        self.adapter = self.root / '_system/scripts/pi-launcher'
        self.agent = self.home / 'TEST-pi-agent'
        self.agent.mkdir()
        self.catalog({'test-provider': {'models': [
            {'id': 'pinned-v1', 'provider': 'test-provider', 'reasoning': True},
            {'id': 'default-v1', 'provider': 'test-provider', 'reasoning': True},
            {'id': 'plain-v1', 'provider': 'test-provider', 'reasoning': False}]},
            'no-auth-provider': {'models': [{'id': 'm', 'reasoning': True}]}})
        (self.agent / 'auth.json').write_text(json.dumps({'test-provider': {'type': 'oauth', 'refresh': 'TEST-refresh'}}))
        (self.agent / 'settings.json').write_text(json.dumps({'defaultProvider': 'test-provider', 'defaultModel': 'default-v1'}))
        self.pi = self.bin / 'TEST-fake-pi'
        self.pi.write_text(FAKE_PI.format(python=PYTHON))
        self.pi.chmod(0o755)
        self.pi_log = self.base / 'fake-pi.log'
        self.env.update({'PI_CODING_AGENT_DIR': str(self.agent), 'TINK_SDLC_PI': str(self.pi),
                         'FAKE_PI_LOG': str(self.pi_log), 'FAKE_PI_DEFAULT': 'test-provider/default-v1'})
        self.report = self.base / 'TEST-notes' / 'build.md'
        self.report.parent.mkdir()
        self.sessions = self.agent / 'sessions' / ('--' + str(self.root).lstrip('/').replace('/', '-') + '--')

    def catalog(self, store):
        (self.agent / 'models-store.json').write_text(json.dumps(store))

    def step(self, name, action, *args, ok=True, env=None):
        result = self.sdlc('step', 'r', name, action, *args, env=env)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def prepare(self, name='build', pin=PIN):
        self.step(name, 'prepare', '--report', str(self.report.with_name(name + '.md')), '--model', pin,
                  '--launcher', str(self.adapter))

    def contract(self, name='build'):
        return json.loads((self.root / f'runs/r/steps/{name}.json').read_text())

    def calls(self):
        return [json.loads(line)['argv'] for line in self.pi_log.read_text().splitlines()] if self.pi_log.exists() else []

    def session_file(self, name='build'):
        [path] = [p for p in self.sessions.glob('*.jsonl') if self.contract(name)['session'] in p.name]
        return path

    def launch(self, name='build'):
        """Launch, then wait for the fake Pi's first answer so later steps see a settled session."""
        self.step(name, 'launch')
        for _ in range(50):
            if '"assistant"' in self.session_file(name).read_text():
                return
            time.sleep(0.1)
        self.fail('the fake Pi never answered')

    def resolve(self, pin=PIN, operation='launch', session=None, env=None):
        argv = [str(self.adapter), 'resolve', '--for-operation', operation, '--model', pin,
                '--report', str(self.report), '--contract', str(self.root / 'runs/r/steps/build.json')]
        argv += ['--session', session] if session else []
        return subprocess.run(argv, cwd=self.root, capture_output=True, text=True, env={**self.env, **(env or {})})

    def test_launch_and_resume_pass_the_pin_explicitly_and_ignore_pi_defaults(self):
        self.prepare()
        self.launch()
        session = self.contract()['session']
        self.assertTrue(session.startswith('tsdlc-'))
        self.step('build', 'resume')
        launch, resume = self.calls()
        for argv in (launch, resume):
            self.assertEqual(argv[:2], ['--mode', 'json'])
            self.assertEqual(argv[argv.index('--model') + 1], 'test-provider/pinned-v1')
            self.assertEqual(argv[argv.index('--thinking') + 1], 'low')
            self.assertEqual(argv[argv.index('--session-dir') + 1], str(self.sessions))
            self.assertIn(str(self.report.with_name('build.md')), argv[-1])
        self.assertEqual(launch[launch.index('--session-id') + 1], session)
        self.assertEqual(resume[resume.index('--session') + 1], str(self.session_file()))
        for call in self.pi_log.read_text().splitlines():
            recorded = json.loads(call)
            self.assertEqual(recorded['step_session'], '1')
            prompt = recorded['argv'][-1]
            self.assertIn(str(self.root / 'runs/r/brief.md'), prompt)
            self.assertTrue((self.root / 'runs/r/brief.md').is_file())
            self.assertIn(str(self.root / 'stages/03-build/CONTEXT.md'), prompt)
            self.assertTrue((self.root / 'stages/03-build/CONTEXT.md').is_file())
            self.assertIn(str(self.report.with_name('build.md')), prompt)
            self.assertIn('Never run sdlc.py step, stage or decide', prompt)
            # tinkery#615: one 'work only in' sentence read as forbidding the reads the brief named.
            self.assertIn(f'Write only in {self.root}, plus your handoff report', prompt)
            self.assertIn('Outside the checkout you may read, never change, what those approved inputs name', prompt)
            self.assertIn('never read secrets or credentials', prompt)
            self.assertIn('If a named fact cannot be read, say so in the report instead of building around it', prompt)
            self.assertNotIn('Work only in', prompt)
            # tink-sdlc#154: a build worker curled the live site and left a dev server running.
            self.assertIn('Send no requests to production or live endpoints unless the approved inputs allow them', prompt)
            self.assertIn('stop any local server or background process you start before ending your turn', prompt)
            # tink-sdlc#185: two build turns ended uncommitted, so verify had no candidate.
            self.assertIn('As soon as the required machine checks pass, choose the relevant files and commit the candidate.', prompt)
            self.assertIn(f'what still needs human judgment to {self.report} before making any optional edits', prompt)
            self.assertIn(f'If no candidate has passed before you finish, commit your work in {self.root}', prompt)
            self.assertIn('Never run sdlc.py step, stage or decide.', prompt)
            self.assertNotIn('submit --commit', prompt)
            # tink-sdlc#168: fresh steps read the whole 55 KB guide before the first edit.
            guide = self.root / '_system/SDLC.md'
            self.assertIn(f'Of {guide}, read only #implementation-and-verification, #pinned-build-steps', prompt)
            self.assertNotIn('previous step', prompt)
        answers = [json.loads(line)['message']['model'] for line in self.session_file().read_text().splitlines()
                   if '"assistant"' in line]
        self.assertEqual(answers, ['pinned-v1', 'pinned-v1'])
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete')
        self.assertEqual(self.contract()['state'], 'completed')

    def test_verification_authorized_for_this_step_names_only_its_submission_command(self):
        self.step('build', 'prepare', '--report', str(self.report.with_name('build.md')), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '4', '--verify-worker-commit')
        self.launch()
        self.step('build', 'resume')
        for argv in self.calls():
            prompt = argv[-1]
            self.assertIn(f'After writing the handoff and before optional edits, submit the candidate from {self.root}', prompt)
            self.assertIn('`python3 _system/scripts/sdlc.py step r build submit --commit "$(git rev-parse HEAD)"`', prompt)
            self.assertIn('your only allowed sdlc.py step operation. Never run sdlc.py stage or decide.', prompt)

    def test_a_later_step_is_pointed_at_what_the_previous_step_left(self):
        # tink-sdlc#168: a finish step never opened what the stopped step left.
        self.prepare()
        self.launch()
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete')
        self.prepare('fix')
        self.launch('fix')
        prompt = self.calls()[-1][-1]
        self.assertIn(f"The previous step of this run, build, ended completed; read what it left at "
                      f"{self.report.with_name('build.md')}", prompt)
        guide = self.root / '_system/SDLC.md'
        for heading in ('implementation-and-verification', 'pinned-build-steps'):
            self.assertIn(f'#{heading}', prompt)
            self.assertIn('\n## ' + heading.replace('-', ' ').capitalize(), guide.read_text())

    def test_a_step_after_a_failed_verify_is_told_why_it_failed(self):
        # 2026-12-02 Mac dogfood: a repair step never learned the verify error and repeated the miss.
        self.prepare()
        self.launch()
        self.assertNotIn('The last verify', self.calls()[-1][-1])
        (self.root / 'runs/r/checklist.json').write_text(json.dumps({'schema': 1, 'items': [
            {'id': 'a', 'description': 'd', 'verify': 'v',
             'check': {'argv': ['python3', '-c', 'raise SystemExit(3)'], 'timeout_seconds': 20}}]}))
        self.decide('r', 3)
        self.commit_run()
        verified = self.sdlc('verify', 'r', cwd=self.root)
        self.assertNotEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        error = json.loads(self.sdlc('status', 'r', '--json', cwd=self.root).stdout)['run']['verification']['error']
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete')
        self.prepare('fix')
        self.launch('fix')
        self.assertIn(f' The last verify of this run failed: <verify-error>{" ".join(error.split())}</verify-error> '
                      'If that cause still applies on HEAD, fix it first; verify runs again on your commit.',
                      self.calls()[-1][-1])

    def test_the_prompt_quotes_repository_rules_and_asks_the_report_to_answer_each(self):
        # tinkery#1011: socratink's AGENTS.md required a tutor eval for a tutor change; the worker never said.
        agents = self.root / 'AGENTS.md'
        generated = agents.read_text()
        rule = '- TEST rule: a tutor-behaviour change adds an evals/tutor scenario.'
        agents.write_text(f'# TEST project\n\n{rule}\n\n{generated}')
        self.prepare()
        self.launch()
        self.step('build', 'resume')
        duty = ('Before you commit, find each rule there that your change triggers. Under "Repository rules" '
                'in your report, name each one and how you met it, or write "None triggered."')
        for prompt in [argv[-1] for argv in self.calls()]:
            self.assertIn(f"{agents} holds this repository's own rules. Outside its generated blocks it says:\n"
                          f'<repository-rules>\n# TEST project\n{rule}\n</repository-rules>\n {duty}', prompt)
        # A long rules file is still quoted, up to its first 32000 bytes, with the same duty.
        long = f'{rule} ' + 'x' * 40000
        agents.write_text(f'{long}\n{generated}')
        self.step('build', 'resume')
        prompt = self.calls()[-1][-1]
        self.assertIn(f"{agents} holds this repository's own rules. Outside its generated blocks it says "
                      f'(cut at 32000 bytes; read the rest there):\n<repository-rules>\n{long[:32000]}\n'
                      f'</repository-rules>\n {duty}', prompt)
        # The router and stage rules alone are tink-sdlc's, not the repository's: no duty.
        agents.write_text(generated)
        self.step('build', 'resume')
        self.assertNotIn('Repository rules', self.calls()[-1][-1])

    def test_seed_bound_launch_refuses_a_changed_seed_then_names_its_verified_inputs(self):
        run = self.root / 'runs/r'
        (run / 'brief.md').write_text('A conflicting TEST assignment.')
        (run / 'checklist.json').write_text('{"schema":1,"items":[]}')
        original = confirmed(self.base / 'TEST-sessions')
        self.stage('r', 1, '--seed-contract', str(original), '--tinkery', str(TINKERY))
        self.prepare()
        seed = run / 'seed-contract.md'
        seed.write_text('An unconfirmed assignment.')
        self.assertIn('bound seed changed', self.step('build', 'launch', ok=False).stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.contract()['state'], 'prepared')
        seed.write_bytes(original.read_bytes())
        self.launch()
        prompt = self.calls()[0][-1]
        self.assertIn(str(seed), prompt)
        self.assertIn(str(run / 'seed-checks.json'), prompt)
        self.assertNotIn(str(run / 'brief.md'), prompt)

    def test_pending_provisional_checks_and_proposals_are_named_on_launch_and_resume(self):
        records = [command(), provisional(), provisional('false'), {**DEFAULT[0], 'how_to_judge': 'Inspect'}]
        seed = confirmed(self.base / 'TEST-sessions', records)
        self.stage('r', 1, '--seed-contract', str(seed), '--tinkery', str(TINKERY))
        target = self.root / 'runs/r/seed-checks.json'
        value = json.loads(target.read_text())
        self.decide('r', 3)
        self.prepare()
        self.launch()
        self.step('build', 'resume')
        prompts = [argv[-1] for argv in self.calls()]
        self.assertEqual(len(prompts), 2)
        for prompt in prompts:
            self.assertIn(f"seed-2: prerequisite: {value['items'][1]['missing']}\n", prompt)
            self.assertIn(f"seed-3: prerequisite: {value['items'][2]['missing']}; proposed: `false` (cwd: .)", prompt)
            self.assertNotIn('seed-1', prompt)
            self.assertNotIn('seed-4', prompt)
            self.assertIn(str(self.root / '_system/SDLC.md') + '#seed-definition-comparison', prompt)
            self.assertIn(str(target), prompt)
            self.assertIn(str(self.root / 'runs/r/checklist.json'), prompt)
            for instruction in ('Once the prerequisite exists', 'keep the original proposal intact',
                                'Activating the proposed cmd in its cwd matches the confirmed seed',
                                "operator's stage-3 approval", 'not proof', 'handoff report',
                                'also list that file under "tests" as a path from the repository root'):
                self.assertIn(instruction, prompt)
        for item in value['items']:
            if item['kind'] == 'provisional':
                item['activation'] = {'cmd': 'true', 'cwd': '.', 'evidence': 'TEST ready'}
        target.write_text(json.dumps(value))
        self.decide('r', 3)
        self.step('build', 'resume')
        self.assertNotIn('provisional', self.calls()[-1][-1].lower())

    def test_full_profile_launch_and_resume_name_existing_approved_inputs(self):
        self.new_run('full-run', profile='full')
        run_dir = self.root / 'runs/full-run'
        self.report_full = self.base / 'TEST-notes' / 'full-build.md'
        prepared = self.sdlc('step', 'full-run', 'build', 'prepare', '--report', str(self.report_full),
                             '--model', PIN, '--launcher', str(self.adapter))
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        launched = self.sdlc('step', 'full-run', 'build', 'launch')
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        session = json.loads(launched.stdout)['session']
        for _ in range(50):
            session_files = [path for path in self.sessions.glob('*.jsonl') if session in path.name]
            if session_files and '"assistant"' in session_files[0].read_text():
                break
            time.sleep(0.1)
        else:
            self.fail('the fake Pi never answered the full-profile launch')
        resumed = self.sdlc('step', 'full-run', 'build', 'resume')
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        prompts = [json.loads(line)['argv'][-1] for line in self.pi_log.read_text().splitlines()]
        self.assertEqual(len(prompts), 2)
        expected = [run_dir / '01-plan/output/intent.md', run_dir / '02-design/output/spec.md',
                    run_dir / '03-build/output/plan.md', self.root / 'stages/03-build/CONTEXT.md']
        for prompt in prompts:
            for path in expected:
                self.assertTrue(path.is_file(), path)
                self.assertIn(str(path), prompt)
            self.assertIn(str(self.report_full), prompt)
            self.assertIn('Never run sdlc.py step, stage or decide', prompt)

    def test_completion_waits_for_a_finished_pinned_turn_and_resume_can_finish_it(self):
        self.prepare()
        self.step('build', 'launch', env={'FAKE_PI_PAUSED': '1'})
        for _ in range(50):
            if '"toolResult"' in self.session_file().read_text():
                break
            time.sleep(0.1)
        report = self.report.with_name('build.md')
        report.write_text('TEST handoff left by a paused run')
        result = self.step('build', 'complete', ok=False)
        self.assertIn('not finished', result.stderr)
        self.assertEqual(self.contract()['state'], 'active')
        self.step('build', 'resume')
        self.step('build', 'complete')
        self.assertEqual(self.contract()['state'], 'completed')
        self.assertEqual(len(self.calls()), 2)

    def test_a_stopped_step_completes_as_stopped_and_its_background_child_is_ended(self):
        # tink-sdlc#151: a capped step could never be completed, and a dev server it started kept listening.
        self.prepare()
        child_file = self.base / 'TEST-child.pid'
        self.step('build', 'launch', env={'FAKE_PI_PAUSED': '1', 'FAKE_PI_LINGER': '60', 'FAKE_PI_CHILD': str(child_file)})
        for _ in range(50):
            if child_file.exists() and child_file.read_text():
                break
            time.sleep(0.1)
        pids = [int(Path(str(self.pi_log) + '.pid').read_text()), int(child_file.read_text())]
        self.assertEqual(self.contract()['process_group'], pids[0])
        self.addCleanup(lambda: [subprocess.run(['kill', '-9', str(pid)], capture_output=True) for pid in pids])
        self.assertIn('completion refused', self.step('build', 'complete', ok=False).stderr)
        self.step('build', 'resume', '--stopped-by', 'cap', ok=False)
        result = self.step('build', 'complete', '--stopped-by', 'cap')
        self.assertIn(f"Ended the step's process group {pids[0]}", result.stdout)
        self.assertIn('stopped (at its response cap), not as an ended turn; it left no report', result.stdout)
        for pid in pids:
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail(f'process {pid} survived the stop')
        contract = self.contract()
        self.assertEqual((contract['state'], contract['stopped_by'], contract['report_sha256']), ('stopped', 'cap', None))
        run = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(run['steps'], [{'name': 'build', 'state': 'stopped', 'stopped_by': 'cap'}])
        self.assertNotIn('build', run['next_action'])
        self.step('build', 'complete', ok=False)
        self.step('build', 'complete', '--stopped-by', 'operator', ok=False)

    def test_a_capped_step_is_stopped_at_its_cap_with_its_children_and_cannot_resume(self):
        # tink-sdlc#151: the operator's 40 s polling let a step capped at 8 responses reach 13.
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '3')
        child_file = self.base / 'TEST-child.pid'
        self.step('build', 'launch', env={'FAKE_PI_MORE': '20', 'FAKE_PI_CHILD': str(child_file), 'FAKE_PI_PROOF': '1'})
        pid = int(Path(str(self.pi_log) + '.pid').read_text())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail('the capped worker was not stopped')
        answers = [line for line in self.session_file().read_text().splitlines() if '"assistant"' in line]
        self.assertEqual(len(answers), 3)
        child = int(child_file.read_text())
        self.addCleanup(lambda: subprocess.run(['kill', '-9', str(child)], capture_output=True))
        [log] = (self.root / 'runs/r/steps').glob('build.launch-*.pi.log')
        for _ in range(100):
            if 'response cap 3 reached' in log.read_text():
                break
            time.sleep(0.1)
        else:
            self.fail('the watcher did not report the cap: ' + log.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        status = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        [step] = status['steps']
        self.assertEqual(step['state'], 'active')
        self.assertEqual(step['cap_stop']['cap'], 3)
        self.assertIn('game.js', step['cap_stop']['changed_files'])
        self.assertIn('style.css', step['cap_stop']['changed_files'])
        self.assertEqual(step['cap_stop']['unfinished_files'], ['style.css'])
        self.assertEqual(step['cap_stop']['omitted_unfinished_files'], 0)
        self.assertIn('Uncommitted at stop: style.css', self.sdlc('status', 'r').stdout)
        self.assertEqual(step['cap_stop']['shell'], {
            'command': 'node tests/game.mjs', 'output': 'PASS TEST browser check', 'error': False})
        self.assertIn('complete --stopped-by cap', status['next_action'])
        self.assertEqual(status['verification_status'], 'not-run')
        checkpoint = self.root / 'runs/r/steps/build.cap-stop'
        original = checkpoint.read_text()
        stopped = json.loads(original)
        stopped['shell']['error'] = True
        checkpoint.write_text(json.dumps(stopped))
        self.assertIn('Last shell result (error, not Verify)', self.sdlc('status', 'r').stdout)
        checkpoint.write_text(json.dumps({**json.loads(original), 'session': 'TEST wrong session'}))
        self.assertNotIn('cap_stop', json.loads(self.sdlc('status', 'r', '--json').stdout)['run']['steps'][0])
        checkpoint.write_text(original)
        self.assertIn('already holds its cap of 3 responses', self.step('build', 'resume', ok=False).stderr)
        self.assertEqual(len(self.calls()), 1)
        self.report.with_name('build.md').write_text('TEST report')
        self.assertIn('complete --stopped-by cap', self.step('build', 'complete', ok=False).stderr)
        session = self.session_file()
        rows = [json.loads(line) for line in session.read_text().splitlines()]
        rows[-1]['message']['stopReason'] = 'stop'
        session.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        checkpoint.unlink()
        self.assertIn('complete --stopped-by cap', self.step('build', 'complete', ok=False).stderr)
        self.step('build', 'complete', '--stopped-by', 'operator')
        self.assertEqual((self.contract()['state'], self.contract()['stopped_by']), ('stopped', 'cap'))
        # An older client can still have recorded an operator stop before evidence arrived.
        contract = checkpoint.with_suffix('.json')
        contract.write_text(json.dumps({**self.contract(), 'stopped_by': 'operator'}))
        checkpoint.write_text(original)
        status = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(status['steps'][0]['cap_stop'], step['cap_stop'])
        self.assertEqual(status['steps'][0]['stopped_by'], 'cap')

    def wait_for(self, predicate, message):
        for _ in range(200):
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def launch_with_paused_checkpoint(self, *, legacy_marker=False, fail_write=False):
        steps = self.root / 'runs/r/steps'
        marker = steps / 'build.cap-stopping'
        checkpoint = steps / 'build.cap-stop'
        steps.mkdir(exist_ok=True)
        if not legacy_marker:
            marker.mkdir()  # An atomic replace of the legacy marker path must fail.
        if fail_write:
            checkpoint.mkdir()  # An atomic replace of the checkpoint path must fail.
        waiting = self.base / 'TEST-checkpoint-waiting'
        release = self.base / 'TEST-checkpoint-release'
        source = self.adapter.read_text()
        anchor = '    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:'
        self.assertEqual(source.count(anchor), 1)
        suffixes = ('.cap-stop', '.cap-stopping') if fail_write else ('.cap-stop',)
        source = source.replace(anchor,
                                f"    if path.suffix in {suffixes!r}:\n"
                                f"        Path({str(waiting)!r}).touch()\n"
                                "        deadline = time.monotonic() + 20\n"
                                f"        while not Path({str(release)!r}).exists():\n"
                                "            if time.monotonic() >= deadline:\n"
                                "                raise OSError('TEST checkpoint wait timed out')\n"
                                "            time.sleep(0.05)\n" + anchor)
        if legacy_marker:
            # A launcher prepared before cap-aware finished replies.
            source = source.replace("    print(json.dumps(reply))",
                                    "    reply.pop('response_cap_reached', None)\n    print(json.dumps(reply))")
        self.adapter.write_text(source)
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '1')
        self.step('build', 'launch', env={'FAKE_PI_LINGER': '60'})
        contract = self.contract()
        group = contract['process_group']
        log, = steps.glob('build.launch-*.pi.log')

        def release_checkpoint():
            release.touch()
            self.wait_for(lambda: 'response cap 1 reached' in log.read_text(), 'watcher did not finish')

        self.addCleanup(release_checkpoint)
        self.wait_for(waiting.is_file, 'watcher did not attempt to save the checkpoint')
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)
        self.assertIn('"stopReason": "stop"', self.session_file().read_text())
        self.report.write_text('TEST handoff')
        if legacy_marker:
            marker.write_text(json.dumps({'session': contract['session'], 'process_group': group, 'cap': 1}))
        return checkpoint, log, release_checkpoint

    def assert_cap_awaits_stop(self):
        run = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        [step] = run['steps']
        self.assertEqual((step['state'], step['turn']), ('active', 'not-ended'))
        self.assertIs(step.get('response_cap_reached'), True)
        self.assertNotIn('cap_stop', step)
        self.assertIn('complete --stopped-by cap', run['next_action'])
        self.assertEqual(run['verification_status'], 'not-run')
        self.assertIn('reached its response cap', json.loads(self.step('build', 'show').stdout)['observed_turn'])
        self.assertIn('complete --stopped-by cap', self.step('build', 'complete', ok=False).stderr)
        self.assertEqual(self.contract()['state'], 'active')

    def test_pending_legacy_marker_guides_status_before_checkpoint(self):
        checkpoint, _, release = self.launch_with_paused_checkpoint(legacy_marker=True)
        self.assert_cap_awaits_stop()
        release()
        self.assertTrue(checkpoint.is_file())

    def test_unwritable_marker_cannot_hide_a_late_checkpoint(self):
        _, _, release = self.launch_with_paused_checkpoint()
        self.assert_cap_awaits_stop()
        self.step('build', 'complete', '--stopped-by', 'operator')
        self.assertEqual((self.contract()['state'], self.contract()['stopped_by']), ('stopped', 'cap'))
        release()
        run = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(run['steps'][0]['cap_stop']['cap'], 1)
        self.assertEqual(run['verification_status'], 'not-run')

    def test_failed_checkpoint_write_leaves_cap_enforced_and_visible(self):
        _, log, release = self.launch_with_paused_checkpoint(fail_write=True)
        release()
        self.assertIn('could not save cap-stop evidence', log.read_text())
        self.assert_cap_awaits_stop()
        self.step('build', 'complete', '--stopped-by', 'cap')
        self.assertEqual((self.contract()['state'], self.contract()['stopped_by']), ('stopped', 'cap'))

    def test_normal_turn_below_cap_completes(self):
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '2')
        self.launch()
        self.report.write_text('TEST handoff')
        group = self.contract()['process_group']

        def exited():
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            return False

        self.wait_for(exited, 'normal worker did not exit')
        run = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(run['steps'][0]['turn'], 'ended')
        self.assertIn('then run python3 _system/scripts/sdlc.py step r build complete.', run['next_action'])
        self.step('build', 'complete')
        self.assertEqual(self.contract()['state'], 'completed')
        self.assertNotIn('stopped_by', self.contract())

    def test_report_and_final_response_cannot_complete_while_capped_worker_is_live(self):
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '2')
        self.step('build', 'launch', env={'FAKE_PI_LINGER': '20'})
        for _ in range(30):
            if '"stopReason": "stop"' in self.session_file().read_text():
                break
            time.sleep(0.1)
        try:
            self.report.write_text('TEST report')
            status = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
            self.assertIn('Wait for it to exit', status['next_action'])
            self.assertNotIn('then run', status['next_action'])
            self.assertIn('capped worker process is still present', self.step('build', 'complete', ok=False).stderr)
            self.assertEqual(self.contract()['state'], 'active')
        finally:
            self.step('build', 'complete', '--stopped-by', 'operator')

    def test_cap_stops_child_after_worker_leader_exits(self):
        source = self.adapter.read_text()
        anchor = '    path, group = Path(args.session_file), args.group'
        self.assertEqual(source.count(anchor), 1)
        self.adapter.write_text(source.replace(anchor, '    time.sleep(1)\n' + anchor))
        child_file = self.base / 'TEST-child.pid'
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '1')
        self.step('build', 'launch', env={'FAKE_PI_CHILD': str(child_file)})
        self.wait_for(child_file.is_file, 'the stand-in did not start its child')
        child = int(child_file.read_text())
        self.addCleanup(lambda: subprocess.run(['kill', '-9', str(child)], capture_output=True))
        checkpoint = self.root / 'runs/r/steps/build.cap-stop'
        self.wait_for(checkpoint.is_file, 'the watcher lost the cap when the leader exited')
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_a_stop_refuses_a_process_group_that_is_no_longer_the_step(self):
        self.prepare()
        self.launch()
        contract_path = self.root / 'runs/r/steps/build.json'
        stranger = subprocess.Popen(['sleep', '60'], start_new_session=True)
        self.addCleanup(stranger.wait)
        self.addCleanup(stranger.kill)
        contract_path.write_text(json.dumps({**self.contract(), 'process_group': stranger.pid}))
        result = self.step('build', 'complete', '--stopped-by', 'operator', ok=False)
        self.assertIn('no longer this step', result.stderr)
        self.assertIsNone(stranger.poll())
        self.assertEqual(self.contract()['state'], 'active')

    def test_a_final_answer_off_the_pin_cannot_complete(self):
        self.prepare()
        self.launch()
        rows = self.session_file().read_text().splitlines()
        drift = {'type': 'message', 'id': 'drift002', 'parentId': json.loads(rows[-1])['id'], 'timestamp': 't',
                 'message': {'role': 'assistant', 'provider': 'test-provider', 'model': 'default-v1',
                             'stopReason': 'stop'}}
        self.session_file().write_text('\n'.join(rows + [json.dumps(drift)]) + '\n')
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete', ok=False)
        self.assertEqual(self.contract()['state'], 'active')
        self.assertEqual(len(self.calls()), 1)

    def test_pi_session_dir_override_is_honored_on_launch_and_resume(self):
        self.sessions = self.base / 'TEST-sessions'
        self.env['PI_CODING_AGENT_SESSION_DIR'] = str(self.sessions)
        self.prepare()
        self.launch()
        self.step('build', 'resume')
        for argv in self.calls():
            self.assertEqual(argv[argv.index('--session-dir') + 1], str(self.sessions))
        self.assertFalse((self.agent / 'sessions').exists())

    def test_a_session_launched_with_a_session_dir_override_is_found_without_it(self):
        self.sessions = self.base / 'TEST-sessions'
        self.prepare()
        self.step('build', 'launch', env={'PI_CODING_AGENT_SESSION_DIR': str(self.sessions)})
        for _ in range(50):
            if '"assistant"' in self.session_file().read_text():
                break
            time.sleep(0.1)
        shown = json.loads(self.step('build', 'show').stdout)
        self.assertNotIn('missing', json.dumps(shown))
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete')
        self.assertEqual(self.contract()['state'], 'completed')
        session = self.contract()['session']
        self.session_file().unlink()
        self.assertIn('missing', self.resolve(operation='resume', session=session).stderr)

    def test_resume_refuses_a_session_that_drifted_off_the_pin_without_starting_pi(self):
        self.prepare()
        self.launch()
        rows = self.session_file().read_text().splitlines()
        last = json.loads(rows[-1])['id']
        drift = {'type': 'message', 'id': 'drift001', 'parentId': last, 'timestamp': 't',
                 'message': {'role': 'assistant', 'provider': 'test-provider', 'model': 'default-v1'}}
        self.session_file().write_text('\n'.join(rows + [json.dumps(drift)]) + '\n')
        result = self.step('build', 'resume', ok=False)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.contract()['state'], 'active')
        self.assertIn('pi-launcher', result.stderr + self.resolve(operation='resume', session=self.contract()['session']).stderr)

    def test_missing_or_archived_session_is_refused_not_replaced(self):
        self.prepare()
        self.launch()
        session = self.contract()['session']
        archive = self.agent / 'sessions-archive' / '20261124'
        archive.mkdir(parents=True)
        self.session_file().rename(archive / 'moved.jsonl')
        self.assertIn('archived', self.resolve(operation='resume', session=session).stderr)
        self.step('build', 'resume', ok=False)
        (archive / 'moved.jsonl').unlink()
        self.assertIn('missing', self.resolve(operation='resume', session=session).stderr)
        self.step('build', 'resume', ok=False)
        self.assertEqual(len(self.calls()), 1)

    def test_unavailable_or_implicit_pins_refuse_before_pi_starts(self):
        refusals = {
            'test-provider/unknown-v1:low': "not in Pi's local catalog",
            'no-auth-provider/m:low': 'no stored Pi credential',
            'test-provider/pinned-v1': 'thinking level explicitly',
            'test-provider/plain-v1:high': 'does not reason',
        }
        for index, (pin, reason) in enumerate(refusals.items()):
            with self.subTest(pin=pin):
                self.prepare(f'build{index}', pin)
                result = self.step(f'build{index}', 'launch', ok=False)
                self.assertEqual(self.contract(f'build{index}')['state'], 'prepared', result.stderr)
                self.assertIn(reason, self.resolve(pin).stderr)
        self.assertEqual(self.calls(), [])
        (self.agent / 'auth.json').unlink()
        self.assertIn('missing', self.resolve().stderr)

    def test_resolve_opens_no_connection_and_starts_no_process(self):
        self.prepare()
        guard = ('import runpy, socket, subprocess, sys\n'
                 'def refuse(*a, **k): raise AssertionError("resolve tried to reach out")\n'
                 'socket.socket = socket.create_connection = subprocess.Popen = refuse\n'
                 'sys.argv = sys.argv[1:]\n'
                 'runpy.run_path(sys.argv[0], run_name="__main__")\n')
        argv = [PYTHON, '-c', guard, str(self.adapter), 'resolve', '--for-operation', 'launch',
                '--model', PIN, '--report', str(self.report), '--contract', str(self.root / 'runs/r/steps/build.json')]
        dead = {'HTTPS_PROXY': 'http://127.0.0.1:9', 'HTTP_PROXY': 'http://127.0.0.1:9', 'ALL_PROXY': 'http://127.0.0.1:9'}
        result = subprocess.run(argv, cwd=self.root, capture_output=True, text=True, env={**self.env, **dead})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {'protocol': 'tink-sdlc-launcher', 'api_version': 1,
                                                      'operation': 'launch', 'model': PIN})
        self.assertEqual(self.calls(), [])

    def test_a_run_answering_on_another_model_is_stopped_and_left_uncertain(self):
        self.prepare()
        self.launch()
        started = time.monotonic()
        result = self.step('build', 'resume', ok=False,
                           env={'FAKE_PI_ANSWER': 'test-provider/default-v1', 'FAKE_PI_LINGER': '30'})
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(self.contract()['state'], 'uncertain', result.stderr)
        pid = int(Path(str(self.pi_log) + '.pid').read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail('the drifting Pi run was not stopped')
        self.step('build', 'resume', ok=False)
        self.assertEqual(len(self.calls()), 2)

    def test_a_resumed_turn_still_thinking_is_admitted_on_its_recorded_prompt(self):
        # A long first turn on resume used to strand the step `uncertain` with Pi still working.
        self.prepare()
        self.launch()
        self.step('build', 'resume', env={'FAKE_PI_THINK': '5', 'TINK_SDLC_PI_ADMISSION': '1'})
        self.assertEqual(self.contract()['state'], 'active')
        for _ in range(100):
            if self.session_file().read_text().count('"assistant"') == 2:
                break
            time.sleep(0.1)
        self.report.with_name('build.md').write_text('TEST handoff')
        self.step('build', 'complete')
        self.assertEqual(len(self.calls()), 2)

    def test_a_resume_that_never_records_its_prompt_stays_uncertain(self):
        self.prepare()
        self.launch()
        quiet = self.bin / 'TEST-quiet-pi'
        quiet.write_text(f'#!{PYTHON}\nimport time\ntime.sleep(5)\n')
        quiet.chmod(0o755)
        self.step('build', 'resume', ok=False, env={'TINK_SDLC_PI': str(quiet), 'TINK_SDLC_PI_ADMISSION': '1'})
        self.assertEqual(self.contract()['state'], 'uncertain')

    def test_pi_failing_before_admission_leaves_the_step_uncertain(self):
        self.prepare()
        self.step('build', 'launch', ok=False, env={'FAKE_PI_EXIT': '3'})
        self.assertEqual(self.contract()['state'], 'uncertain')
        self.step('build', 'launch', ok=False)
        self.assertEqual(len(self.calls()), 1)

    def test_opted_in_worker_cap_records_no_candidate_without_an_external_complete(self):
        self.step('build', 'prepare', '--report', str(self.report), '--model', PIN,
                  '--launcher', str(self.adapter), '--max-responses', '3', '--verify-worker-commit')
        self.step('build', 'launch', env={'FAKE_PI_MORE': '20', 'FAKE_PI_PROOF': '1'})
        self.wait_for(lambda: self.contract()['candidate_verification']['state'] == 'no-candidate',
                      'the independent verifier did not record the missing worker submission')
        source = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        [step] = source['steps']
        self.assertEqual((step['state'], step['turn']), ('active', 'not-ended'))
        self.assertIs(step['response_cap_reached'], True)
        self.assertEqual(step['cap_stop']['cap'], 3)
        self.assertEqual(step['candidate_verification']['state'], 'no-candidate')
        self.assertNotIn('receipt', step['candidate_verification'])
        self.assertEqual(source['verification_status'], 'not-run')
        self.assertIn('complete --stopped-by cap', source['next_action'])
