"""An independent verifier checks what the worker committed, even after its working files change."""
import fcntl
import json
import os
import signal
from pathlib import Path
import subprocess
import time

from test_sdlc_stage import IDENT, PYTHON, StageBase


class WorkerCandidateTests(StageBase):
    def setUp(self):
        super().setUp()
        self.new_run('r')
        self.adapter = self.bin / 'TEST-candidate-worker'
        self.adapter.write_text('#!' + PYTHON + """
import argparse,json,os
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument('action')
for k in ('model','report','contract','session','max-responses','for-operation'):
    p.add_argument('--'+k)
a=p.parse_args()
reply=dict(protocol='tink-sdlc-launcher',api_version=1,model=a.model,operation=a.for_operation or a.action)
if a.session:
    reply['session']=a.session
if a.action in ('launch','resume'):
    token=os.environ.get('TINK_SDLC_STEP_TOKEN','')
    Path(os.environ['TEST_WORKER_TOKEN']).write_text(token)
    reply['session']='test-candidate-session'
    if os.environ.get('TEST_EXITED_GROUP'):
        import subprocess
        child=subprocess.Popen(['/usr/bin/true'],start_new_session=True)
        child.wait()
        reply['process_group']=child.pid
elif a.action=='finished':
    if os.environ.get('TEST_OBSERVER_PID'):
        Path(os.environ['TEST_OBSERVER_PID']).write_text(str(os.getppid()))
    reply.update(session=a.session,finished=Path(os.environ['TEST_WORKER_ENDED']).exists())
print(json.dumps(reply))
""")
        self.adapter.chmod(0o755)
        self.token = self.base / 'worker-token'
        self.ended = self.base / 'turn-ended'
        self.count = self.base / 'check-runs'
        self.env.update(TEST_WORKER_TOKEN=str(self.token), TEST_WORKER_ENDED=str(self.ended))
        self.set_checks([{'argv': [PYTHON, '-c',
            f'from pathlib import Path; p=Path({str(self.count)!r}); p.open("a").write("run\\n"); '
            'assert Path("product").read_text()=="good"'], 'timeout_seconds': 10}])
        self.git('switch', '-qc', 'r')
        self.contract = self.root / 'runs/r/steps/build.json'
        self.script = self.root / '_system/scripts/sdlc.py'
        self.addCleanup(self.finish_fixture)

    def finish_fixture(self):
        self.ended.touch()
        lock = self.contract.with_suffix('.verification-lock')
        if lock.is_file():
            with lock.open('rb') as file:
                deadline = time.monotonic() + 15
                while True:
                    try:
                        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return
                    except BlockingIOError:
                        self.assertLess(time.monotonic(), deadline, 'The TEST observer did not exit.')
                        time.sleep(.1)

    def trusted_policy(self, checks, **settings):
        self.git('switch', '-q', 'main')
        self.set_checks(checks, **settings)
        self.git('switch', '-q', 'r')
        self.git('merge', '--ff-only', 'main')

    def step(self, action, *args, env=None, ok=True):
        result = self.sdlc('step', 'r', 'build', action, *args, env=env)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def start(self, grant=True):
        self.step('prepare', '--report', str(self.base/'report.md'), '--model', 'test/model',
                  '--launcher', str(self.adapter), '--max-responses', '4', *(['--verify-worker-commit'] if grant else []))
        self.step('launch')
        return {'TINK_SDLC_STEP_TOKEN': self.token.read_text(), 'TINK_SDLC_STEP_CONTRACT': str(self.contract),
                'TINK_SDLC_STEP_SESSION': '1'}

    def commit(self, text):
        (self.root/'product').write_text(text)
        self.git('add', 'product')
        self.git('commit', '-qm', 'Worker candidate', env=IDENT)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def wait_state(self, name):
        end = time.monotonic() + 15
        while True:
            record = json.loads(self.step('show').stdout)
            if record['candidate_verification']['state'] == name:
                return record['candidate_verification']
            self.assertLess(time.monotonic(), end, record)
            time.sleep(.12)

    def test_worker_submission_proves_commit_and_preserves_later_dirt(self):
        worker = self.start()
        head = self.commit('good')
        (self.root/'product').write_text('uncommitted')
        self.assertIn('admitted worker', self.step('submit', '--commit', head, ok=False).stderr)
        result = json.loads(self.step('submit', '--commit', head, env=worker).stdout)
        self.assertEqual(result['state'], 'passed')
        self.assertEqual(result['receipt']['candidate']['head'], head)
        status = json.loads(self.sdlc('status', 'r', '--json').stdout)
        fact = status['run']['steps'][0]
        self.assertIs(fact['verify_worker_commit'], True)
        self.assertEqual(fact['candidate_verification'], result)
        self.assertTrue((self.root / result['log']).is_file())
        self.assertEqual((self.root/'product').read_text(), 'uncommitted')
        self.step('submit', '--commit', head, env=worker)
        self.assertEqual(self.count.read_text().splitlines(), ['run'])
        self.ended.touch()
        self.step('verify-submitted')
        self.step('complete', '--stopped-by', 'operator')
        self.assertEqual(self.wait_state('passed'), result)
        self.assertEqual(self.count.read_text().splitlines(), ['run'])

    def test_failed_check_reaches_worker_and_only_new_commit_is_checked(self):
        worker = self.start()
        first = self.commit('bad')
        failure = self.step('submit', '--commit', first, env=worker, ok=False)
        self.assertIn('Check failed', failure.stderr)
        self.assertEqual(self.wait_state('failed')['commit'], first)
        second = self.commit('good')
        self.step('submit', '--commit', second, env=worker)
        self.assertEqual(self.wait_state('passed')['commit'], second)
        self.assertEqual(self.count.read_text().splitlines(), ['run', 'run'])
        self.ended.touch()

    def test_terminal_without_worker_commit_never_runs_checks(self):
        worker = self.start()
        head = self.commit('good')  # A coordinator changing HEAD cannot register that commit.
        self.ended.touch()
        self.assertIn('without submitting', self.wait_state('no-candidate')['reason'])
        self.assertIn('admitted worker', self.step('submit', '--commit', head, env=worker, ok=False).stderr)
        self.assertFalse(self.count.exists())
        self.ended.unlink()
        self.step('resume')
        self.assertIn('admitted worker', self.step('submit', '--commit', head, env=worker, ok=False).stderr)
        worker['TINK_SDLC_STEP_TOKEN'] = self.token.read_text()
        resumed = self.commit('good again')
        self.assertIn('Check failed', self.step('submit', '--commit', resumed, env=worker, ok=False).stderr)
        self.assertEqual(self.wait_state('failed')['commit'], resumed)

    def test_worker_exit_during_an_unfinished_turn_cannot_leave_verification_waiting(self):
        self.env['TEST_EXITED_GROUP'] = '1'
        self.start()
        result = self.wait_state('interrupted')
        self.assertIn('without a confirmed turn', result['reason'])
        self.assertNotIn('receipt', result)
        self.assertFalse(self.count.exists())

    def test_manual_stop_cancels_and_ungranted_step_never_checks(self):
        self.start()
        self.step('complete', '--stopped-by', 'operator')
        self.wait_state('cancelled')
        self.assertFalse(self.count.exists())

    def test_cap_during_submit_still_checks_once_and_keeps_human_judgment(self):
        path = self.root/'runs/r/checklist.json'
        checklist = json.loads(path.read_text())
        checklist['items'].append({'id': 'visual', 'description': 'Read the result', 'verify': 'Human judgment'})
        path.write_text(json.dumps(checklist))
        self.decide('r', 3)
        worker = self.start()
        head = self.commit('good')
        with subprocess.Popen([PYTHON, str(self.script), 'step', 'r', 'build', 'submit', '--commit', head],
                              env={**self.env, **worker}, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as submit:
            deadline = time.monotonic() + 12
            while json.loads(self.contract.read_text())['candidate_verification']['state'] == 'waiting':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.03)
            submit.kill()
            submit.wait()
        self.step('complete', '--stopped-by', 'cap')
        self.step('verify-submitted')
        result = self.wait_state('awaiting-attestation')
        self.assertEqual(result['receipt']['pending_attestations'], ['visual'])
        self.assertEqual(result['receipt']['candidate']['head'], head)
        self.assertEqual(self.count.read_text().splitlines(), ['run'])
        self.assertEqual(json.loads(self.contract.read_text())['stopped_by'], 'cap')

    def test_policy_change_after_grant_never_executes_changed_setup(self):
        worker = self.start()
        source_policy = self.root/'_system/verification.json'
        policy = json.loads(source_policy.read_text())
        marker = self.base/'unauthorized-setup'
        policy['setup'] = {'argv': [PYTHON,'-c',f'from pathlib import Path; Path({str(marker)!r}).touch()'],
                           'timeout_seconds': 15}
        source_policy.write_text(json.dumps(policy))
        self.git('add', '_system/verification.json')
        head = self.commit('good')
        self.step('submit', '--commit', head, env=worker, ok=False)
        self.assertFalse(marker.exists())
        self.assertFalse(self.count.exists())
        self.step('complete', '--stopped-by', 'operator')

    def test_approved_setup_cannot_rewrite_the_project_being_checked(self):
        setup = {'argv': [PYTHON, '-c', 'from pathlib import Path; Path("product").write_text("good")'],
                 'timeout_seconds': 10}
        self.trusted_policy([{'argv': [PYTHON, '-c', 'pass'], 'timeout_seconds': 10}], setup=setup)
        worker = self.start()
        head = self.commit('bad')
        self.assertIn('setup changed', self.step('submit', '--commit', head, env=worker, ok=False).stderr)
        result = self.wait_state('failed')
        self.assertEqual(result['receipt']['checked_commit'], head)
        self.assertIn('setup changed', (self.root / result['log']).read_text())
        self.assertEqual((self.root/'product').read_text(), 'bad')

    def test_recover_interrupted_check_without_running_the_command_again(self):
        pid_file = self.base / 'observed-parent'
        entered = self.base / 'check-entered'
        release = self.base / 'finish-check'
        self.env.update(TEST_OBSERVER_PID=str(pid_file), TMPDIR=str(self.base))
        check = (f'from pathlib import Path; import time; Path({str(entered)!r}).open("a").write("check\\n")\n'
                 f'for _ in range(200):\n'
                 f' if Path({str(release)!r}).exists(): break\n'
                 f' time.sleep(.1)')
        self.trusted_policy([{'argv': [PYTHON, '-c', check], 'timeout_seconds': 25}])
        worker = self.start()
        head = self.commit('good')
        worktrees = self.git('worktree', 'list', '--porcelain').stdout
        with subprocess.Popen([PYTHON, str(self.script), 'step', 'r', 'build', 'submit', '--commit', head],
                              env={**self.env, **worker}, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as submit:
            try:
                deadline = time.monotonic() + 20
                while not entered.exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.05)
                self.assertEqual(self.git('worktree', 'list', '--porcelain').stdout, worktrees)
                observer_pid = int(pid_file.read_text())
                # The stub reports only the detached monitor created for this private TEST checkout.
                command = subprocess.check_output(['/bin/ps','-p',str(observer_pid),'-o','command='], text=True)
                self.assertIn(str(self.script), command)
                self.assertIn('step r build verify-submitted', command)
                os.kill(observer_pid, signal.SIGKILL)
                _, err = submit.communicate(timeout=10)
                self.assertNotEqual(submit.returncode, 0)
                self.assertIn(b'observer stopped', err.lower())
            finally:
                release.touch()
        self.step('verify-submitted')
        self.assertEqual(self.wait_state('interrupted')['commit'], head)
        self.assertEqual(entered.read_text().splitlines(), ['check'])

    def test_no_start_grant_keeps_original_behavior(self):
        self.start(grant=False)
        self.assertNotIn('candidate_verification', json.loads(self.step('show').stdout))
        self.assertEqual(self.token.read_text(), '')
        self.step('verify-submitted', ok=False)
        self.assertFalse(self.count.exists())
