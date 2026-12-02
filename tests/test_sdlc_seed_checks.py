"""Operator-confirmed seed checks are independent acceptance evidence (#194)."""
import json
import os
import re
import shlex
import threading
import time
from tinkery_fixture import TINKERY, confirmed, command, provisional, DEFAULT

from test_sdlc_stage import StageBase, PASSING, IDENT


class SeedChecks(StageBase):
    def bind(self, checks, profile='light'):
        self.new_run('r', profile=profile, approve=False)
        seed = confirmed(self.base / 'TEST-sessions', checks)
        self.stage('r', 1, '--seed-contract', str(seed), '--tinkery', str(TINKERY))
        self.path = self.root / 'runs/r'
        self.set_checks([PASSING])

    def approve_all(self, profile='light'):
        for stage in ([3] if profile == 'light' else [1, 2, 3]):
            self.decide('r', stage)

    def definitions(self):
        return json.loads((self.path / 'seed-checks.json').read_text())

    def save(self, value):
        (self.path / 'seed-checks.json').write_text(json.dumps(value))

    def attest(self, item):
        result = self.sdlc('mark', 'r', item, 'passed', '--evidence', f'synthetic operator observation of {item}',
                           '--reviewer', 'synthetic-operator', '--source', 'isolated-test')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_failing_seed_command_overrules_passing_worker_checks(self):
        self.bind([command('test -f accepted')])
        self.approve_all()
        failed = self.sdlc('verify', 'r')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('Seed check failed: seed-1', failed.stderr)
        receipt = self.path / '04-test/output/verification.json'
        self.assertEqual(json.loads(receipt.read_text())['result'], 'failed')
        (self.root / 'accepted').touch()
        passed = self.sdlc('verify', 'r')
        self.assertEqual(passed.returncode, 0, passed.stderr)
        record = json.loads(receipt.read_text())
        self.assertEqual(record['seed_checks'], {'seed-1': 'proven'})
        self.assertEqual(record['checklist_items'], {'a': 'proven'})
        log = (self.path / '04-test/output/test-log.md').read_text()
        self.assertIn('# seed check seed-1', log)
        self.assertIn('# checklist item a', log)

    def test_seed_edit_drop_and_file_removal_stale_definition_gate(self):
        self.bind([command()], profile='full')
        self.approve_all('full')
        original = self.definitions()
        for mutation in ['edit', 'drop', 'remove']:
            with self.subTest(mutation=mutation):
                changed = json.loads(json.dumps(original))
                if mutation == 'edit':
                    changed['items'][0]['description'] = 'weaker'
                elif mutation == 'drop':
                    changed['items'] = []
                self.save(changed)
                if mutation == 'remove':
                    (self.path / 'seed-checks.json').unlink()
                status = self.sdlc('status', 'r').stdout
                self.assertIn('Stage 1: stale', status)
                self.assertIn('Stage 3: stale', status)
                self.assertNotEqual(self.sdlc('verify', 'r').returncode, 0)
                # Changed/removed checks are explicit departures, not seed equality.
                if mutation != 'remove':
                    view = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
                    self.assertTrue(view['definition']['departures'])
                self.assertNotEqual(self.sdlc('decide', 'r', '3', 'approved', '--reviewer', 'h',
                                              '--source', 's', '--reason', 'r').returncode, 0)
                self.save(original)

    def test_judge_requires_operator_attestation_but_command_does_not(self):
        self.bind([command(), DEFAULT[0]])
        self.approve_all()
        self.assertNotEqual(self.sdlc('verify', 'r').returncode, 0)
        status = self.sdlc('status', 'r').stdout
        self.assertIn('seed-2', status)
        mark = self.sdlc('mark', 'r', 'seed-2', 'passed', '--evidence', 'worker guess')
        self.assertNotEqual(mark.returncode, 0)
        self.assertIn('operator', mark.stderr)
        self.attest('seed-2')
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.path / '04-test/output/verification.json').read_text())
                         ['seed_checks']['seed-2'], 'attested')

    def test_incomplete_hint_prints_a_mark_each_item_accepts(self):
        # #139: the pi-pulse run copied the hint for a judge check and mark refused it.
        self.bind([command(), DEFAULT[0]])
        (self.path / 'checklist.json').write_text(json.dumps({'schema': 1, 'items': [
            {'id': 'a', 'description': 'd', 'verify': 'v'}]}))
        self.approve_all()
        failed = self.sdlc('verify', 'r')
        self.assertIn('Checklist incomplete: a, seed-2', failed.stderr)
        hints = dict(re.findall(r'mark ([\w, -]+?) with: sdlc\.py (mark .+?)(?=; mark |\)$)', failed.stderr.strip()))
        self.assertEqual(sorted(hints), ['a', 'seed-2'], failed.stderr)
        for item, template in hints.items():
            filled = (template.replace('<id>', item).replace('...', f'synthetic operator observation of {item}')
                      .replace('REVIEWER', 'synthetic-operator').replace('SOURCE', 'isolated-test'))
            marked = self.sdlc(*shlex.split(filled))
            self.assertEqual(marked.returncode, 0, filled + marked.stderr)
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_one_quote_cannot_attest_several_judge_checks(self):
        # #77: the Stacker run recorded one operator quote for four marks (tink-arcade runs/stacker/marks/).
        sound = dict(command(), expect='sound plays on the intended output device')
        self.bind([command(), DEFAULT[0], sound, command()])
        # #99 removes command-expect marks. Preserve #77's protection for human judge checks.
        value = self.definitions()
        for item in value['items']:
            if item['kind'] == 'cmd':
                item.update(kind='judge', how_to_judge=item.pop('expect'))
                item.pop('cmd')
                item.pop('cwd')
        self.save(value)
        self.approve_all()
        quote = 'i played it. it was pretty perfect haha'

        def mark(item, *extra, evidence=quote, result='passed'):
            return self.sdlc('mark', 'r', item, result, '--evidence', evidence, '--reviewer', 'synthetic-operator',
                             '--source', 'isolated-test', *extra)

        first = mark('seed-1')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('exit zero; output looks right', first.stdout)  # The mark shows its own expectation.
        for item in ('seed-2', 'seed-3', 'seed-4'):
            refused = mark(item)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('seed-1', refused.stderr)
            self.assertIn('--covers-all', refused.stderr)
        self.assertEqual(len(list((self.path / 'marks').glob('*.json'))), 1)
        # Distinct evidence passes, an explicit shared record passes and says so, and unknown blocks verify.
        self.assertEqual(mark('seed-2', evidence='the style matches the arcade').returncode, 0)
        self.assertEqual(mark('seed-4', '--covers-all').returncode, 0)
        self.assertEqual(mark('seed-3', evidence='did not listen for the device', result='unknown').returncode, 0)
        status = self.sdlc('status', 'r').stdout
        self.assertIn('evidence covers several expectations', status)
        self.assertNotEqual(self.sdlc('verify', 'r').returncode, 0)
        self.assertEqual(mark('seed-3', evidence='heard it on the speakers I meant').returncode, 0)
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_passing_verify_with_only_provisional_seed_checks_says_nothing_proves_the_goal(self):
        warning = 'Nothing proves the confirmed goal yet: seed-1 is provisional (awaiting executable exists).'
        self.bind([provisional('./future')])
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)  # Provisional checks stay nonblocking (SDLC.md).
        self.assertIn(warning, result.stdout)
        view = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertTrue(view['next_action'].startswith(warning), view['next_action'])
        self.assertIn('0 attested, 1 provisional)', self.sdlc('status', 'r').stdout)

    def test_one_proven_seed_check_is_proof_of_the_goal(self):
        self.bind([command('test -f accepted')])
        (self.root / 'accepted').touch()
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Nothing proves', result.stdout)
        view = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(view['next_action'], 'independent PR review and release checks. Once the PR is open, record it: python3 _system/scripts/sdlc.py pr r <PR URL>.')

    def test_a_passing_verify_names_pending_live_checks_beside_a_proven_one(self):
        # tinkery#615: one passing seed check must not hide the provisional ones still unproven.
        warning = ('Part of the confirmed goal is unproven: seed-2 is provisional (awaiting executable exists); '
                   'seed-3 is provisional (awaiting executable exists).')
        self.bind([command(), provisional(), provisional('false'), {**DEFAULT[0], 'how_to_judge': 'Inspect'}])
        self.approve_all()
        self.attest('seed-4')
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)  # Provisional checks stay nonblocking (SDLC.md).
        self.assertIn('seed-1: proven, seed-2: pending, seed-3: pending, seed-4: attested', result.stdout)
        self.assertIn(warning, result.stdout)
        view = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        self.assertEqual(view['next_action'], warning + ' Then independent PR review and release checks. Once the PR is open, record it: python3 _system/scripts/sdlc.py pr r <PR URL>.')

    def test_provisional_activation_requires_evidence_and_renewed_review(self):
        self.bind([provisional('./future')])
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.path / '04-test/output/verification.json').read_text())
                         ['seed_checks'], {'seed-1': 'pending'})
        view = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
        pending = next(item for item in view['checklist'] if item['id'] == 'seed-1')
        self.assertEqual(pending['status'], 'pending')
        self.assertEqual(pending['proof'], 'attested')  # API 1 proof describes the path, not completion.
        self.assertTrue(pending['pending'])
        value = self.definitions()
        value['items'][0]['activation'] = {'cmd': 'false', 'cwd': '.', 'evidence': 'executable now exists'}
        self.save(value)
        self.assertIn('Stage 3: stale', self.sdlc('status', 'r').stdout)
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Seed check failed: seed-1', result.stderr)
        # A changed activation needs definition approval, then command output is sufficient.
        value['items'][0]['activation']['cmd'] = 'sh future'
        (self.root / 'future').write_text('test -f feature\n')  # Red at the base commit, green here (#199).
        (self.root / 'feature').write_text('TEST feature\n')
        self.save(value)
        self.assertNotEqual(self.sdlc('verify', 'r').returncode, 0)
        self.approve_all()
        self.assertEqual(self.sdlc('verify', 'r').returncode, 0)

    def test_activation_evidence_paths_must_exist_in_the_checkout(self):
        # Shape of the Stacker run's seed-3 and seed-4 evidence (tink-arcade ca64bd9), whose log was absent (#76).
        self.bind([provisional('./future')])
        value = self.definitions()
        (self.root / 'future').write_text('test -f feature\n')  # Red at the base commit, green here (#199).
        (self.root / 'feature').write_text('TEST feature\n')
        value['items'][0]['activation'] = {
            'cmd': 'sh future', 'cwd': '.',
            'evidence': 'Runs green in 03-build/output/stability-{1,2}.log and 03-build/output/red-probes/; '
                        'the command now ships (see 03-build/output/rules-command.log, tests/test_rules.py).'}
        self.save(value)
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertNotEqual(result.returncode, 0)
        for missing in ('03-build/output/stability-1.log', '03-build/output/stability-2.log',
                        '03-build/output/red-probes/', '03-build/output/rules-command.log', 'tests/test_rules.py'):
            self.assertIn(missing, result.stderr)
        output = self.path / '03-build/output'
        (output / 'red-probes').mkdir(parents=True)
        for name in ('stability-1.log', 'stability-2.log', 'rules-command.log'):
            (output / name).write_text('synthetic log\n')
        result = self.sdlc('verify', 'r')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('tests/test_rules.py', result.stderr)
        self.assertNotIn('rules-command.log', result.stderr)
        (self.root / 'tests').mkdir(exist_ok=True)
        (self.root / 'tests/test_rules.py').write_text('')  # Repository-relative evidence resolves from the root.
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_provisional_cannot_be_marked_or_activated_without_evidence(self):
        self.bind([provisional('false')])
        self.approve_all()
        self.assertNotEqual(self.sdlc('mark', 'r', 'seed-1', 'passed', '--evidence', 'guess').returncode, 0)
        value = self.definitions()
        value['items'][0]['activation'] = {'cmd': 'true', 'cwd': '.', 'evidence': ''}
        self.save(value)
        self.assertNotEqual(self.sdlc('decide', 'r', '3', 'approved', '--reviewer', 'h',
                                      '--source', 's', '--reason', 'r').returncode, 0)
        self.assertNotEqual(self.sdlc('verify', 'r').returncode, 0)

    def test_shell_fields_are_verbatim(self):
        cmd = 'test -d `pwd` && printf "%s" "literal | expect: not a field"'
        self.bind([command(cmd)])
        self.assertEqual(self.definitions()['items'][0]['cmd'], cmd)
        self.approve_all()
        result = self.sdlc('verify', 'r')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Seed checks (operator-confirmed)', result.stdout)
        self.assertIn('Worker-written checks:', result.stdout)

    def test_cwd_and_shell_command_are_preserved(self):
        (self.root / 'sub').mkdir()
        (self.root / 'sub/proof').write_text('exact output\n')
        self.bind([command('cat proof | grep "exact output"', 'sub')])
        self.approve_all()
        self.assertEqual(self.sdlc('verify', 'r').returncode, 0)

    def test_markdown_only_seed_refuses_intake_without_mutation(self):
        self.new_run('r', approve=False)
        seed = self.base / 'seed-contract.md'
        seed.write_text('## Acceptance criteria\nCommand: true\n')
        self.refuses('r', 1, '--seed-contract', str(seed), '--tinkery', str(TINKERY),
                     message='Tinkery')


class SeedTimeout(StageBase):
    """A project sets how long its seed commands may run (#183)."""
    bind = SeedChecks.bind
    approve_all = SeedChecks.approve_all
    SLOW = command('cat proof | grep "exact output"', 'sub')

    def configure(self, **extra):
        self.set_checks([PASSING], **extra)

    def budget(self):
        return json.loads(self.sdlc('status', 'r', '--json').stdout)['run']['actions']['verify']['timeout_seconds']

    def verify_with_late_output(self):
        """Verify while the seed command waits on a FIFO that gets its output 2 s in."""
        log = self.path / '04-test/output/test-log.md'
        log.unlink(missing_ok=True)

        def write_late():
            deadline = time.monotonic() + 60
            while '# seed check seed-1' not in (log.read_text() if log.exists() else ''):
                if time.monotonic() > deadline:
                    return
                time.sleep(0.05)
            time.sleep(2)  # the seed command has now waited 2 s
            for _ in range(30):  # a reader that was already stopped never comes back
                try:
                    fifo = os.open(self.root / 'sub/proof', os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    time.sleep(0.1)
                    continue
                os.write(fifo, b'exact output\n')
                os.close(fifo)
                return
        writer = threading.Thread(target=write_late)
        writer.start()
        result = self.sdlc('verify', 'r')
        writer.join()
        return result

    def test_project_timeout_replaces_the_default_for_seed_commands(self):
        self.bind([self.SLOW])
        self.approve_all()
        (self.root / 'sub').mkdir()
        (self.root / '.gitignore').write_text('sub/proof\n')
        os.mkfifo(self.root / 'sub/proof')
        self.configure(seed_timeout_seconds=1)
        cut = self.verify_with_late_output()
        self.assertNotEqual(cut.returncode, 0)
        self.assertIn('Seed check failed: seed-1', cut.stderr)
        self.configure(seed_timeout_seconds=30)
        passed = self.verify_with_late_output()
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_the_project_timeout_sets_the_verify_budget_and_120_stays_the_default(self):
        self.bind([command()])
        self.approve_all()
        default = self.budget()
        self.configure(seed_timeout_seconds=600)
        self.assertEqual(self.budget(), default + 480)

    def test_without_a_project_timeout_seeds_get_the_longest_project_check_limit(self):
        self.bind([command()])
        self.approve_all()
        gate = {**PASSING, 'timeout_seconds': 600}
        self.set_checks([gate])
        followed = self.budget()
        self.set_checks([gate], seed_timeout_seconds=600)
        self.assertEqual(self.budget(), followed)
        self.set_checks([gate], seed_timeout_seconds=120)
        self.assertEqual(self.budget(), followed - 480)

    def test_dry_run_of_seed_commands_needs_no_configured_checks(self):
        self.bind([command()], profile='full')
        for config in [{'require_tink': False, 'checks': []}, None]:
            with self.subTest(config=config):
                target = self.root / '_system/verification.json'
                if config is None:
                    target.unlink()
                else:
                    target.write_text(json.dumps(config))
                dry = self.sdlc('dry-run', 'r')
                self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)

    def test_invalid_project_timeout_is_refused(self):
        self.bind([command()])
        self.approve_all()
        for value in [0, -5, True, 1.5, '600']:
            with self.subTest(value=value):
                self.configure(seed_timeout_seconds=value)
                refused = self.sdlc('verify', 'r')
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn('seed_timeout_seconds must be a positive whole number', refused.stderr)
                status = json.loads(self.sdlc('status', 'r', '--json').stdout)['run']
                self.assertIn('seed_timeout_seconds must be a positive whole number', status['actions']['verify']['reason'])


class RedAtBase(StageBase):
    """An activated seed test must fail at the run's base commit (#199)."""
    bind = SeedChecks.bind
    approve_all = SeedChecks.approve_all
    definitions = SeedChecks.definitions
    save = SeedChecks.save

    def build(self, script, feature_at_base=False, script_at_base=False, tests=None):
        """Open the build like `stage r 3` does, then commit the candidate after that base.
        `script_at_base` may be the base's own text for the test; `tests` goes into the activation."""
        self.bind([provisional('./future')])
        value = self.definitions()
        value['items'][0]['activation'] = {'cmd': './future', 'cwd': '.', 'evidence': 'TEST future exists',
                                           **({'tests': tests} if tests is not None else {})}
        future = self.root / 'future'
        if feature_at_base:
            (self.root / 'feature').write_text('TEST feature\n')
        if script_at_base:
            future.write_text(script if script_at_base is True else script_at_base)
            future.chmod(0o755)
        self.git('add', '-A')
        self.git('commit', '-qm', 'stage 3 open: r (approved artifacts and receipts)', env=IDENT)
        self.base_commit = self.git('rev-parse', 'HEAD').stdout.strip()
        (self.root / 'feature').write_text('TEST feature\n')
        future.write_text(script)
        future.chmod(0o755)
        self.save(value)
        self.git('add', '-A')
        self.git('commit', '-qm', 'TEST candidate', env=IDENT)
        self.approve_all()
        self.temporary = self.base / 'TEST-tmp'
        self.temporary.mkdir()

    def checkout(self):
        files = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob('*')
                 if path.is_file() and not {'.git', 'runs'} & set(path.relative_to(self.root).parts)}
        return files, self.git('status', '--porcelain', '--', ':!runs').stdout, self.git('worktree', 'list').stdout

    def verify(self, **extra):
        before = self.checkout()
        result = self.sdlc('verify', 'r', env={'TMPDIR': str(self.temporary)})
        self.assertEqual(self.checkout(), before)
        self.assertEqual(list(self.temporary.iterdir()), [])  # The base export is gone.
        receipt = json.loads((self.path / '04-test/output/verification.json').read_text())
        return result, receipt

    def test_a_test_that_passes_at_base_fails_its_seed(self):
        self.build('#!/bin/sh\ntest -f feature\n', feature_at_base=True)
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Seed check failed: seed-1: the test does not depend on the change because it passes at base '
                      + self.base_commit[:12], result.stderr)
        self.assertEqual(receipt['result'], 'failed')
        self.assertEqual(receipt['seed_checks'], {'seed-1': 'failed'})
        self.assertNotIn('red_at_base', receipt)

    def test_a_test_already_at_base_names_no_new_file_and_fails(self):
        self.build('#!/bin/sh\ntest -f feature\n', script_at_base=True)
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('the test does not depend on the change because it names no file that is new since base '
                      + self.base_commit[:12], result.stderr)
        self.assertEqual(receipt['result'], 'failed')

    def test_a_changed_test_listed_in_the_activation_is_red_at_base(self):
        # #212: the regression was edited into a test file that already existed at base.
        self.build('#!/bin/sh\ntest -f feature\n', script_at_base='#!/bin/sh\nexit 0\n', tests=['future'])
        result, receipt = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt['red_at_base'], {'base': self.base_commit,
                                                  'seeds': ['seed-1 red at base, green at candidate'],
                                                  'copied': {'seed-1': ['future']}})
        log = (self.path / '04-test/output/test-log.md').read_text()
        self.assertIn(f'# seed-1 at base {self.base_commit}, with future from the candidate', log)

    def test_a_separate_listed_test_is_copied_and_named_in_the_receipt(self):
        # The Socratink case: the command runs a script that reads a changed test file.
        (self.root / 'check.sh').write_text('true\n')
        self.build('#!/bin/sh\n. ./check.sh\n', script_at_base=True, tests=['check.sh'])
        (self.root / 'check.sh').write_text('test -f feature\n')
        self.git('commit', '-qam', 'TEST changed check', env=IDENT)
        self.approve_all()
        result, receipt = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt['red_at_base']['copied'], {'seed-1': ['check.sh']})

    def test_a_listed_test_that_is_missing_or_a_symlink_fails(self):
        outside = self.base / 'TEST-outside.sh'
        outside.write_text('true\n')
        (self.root / 'link.sh').symlink_to(outside)
        for listed, refusal in [('missing.sh', 'activation test missing.sh is not a file in this checkout'),
                                ('link.sh', 'activation test link.sh passes through a symlink')]:
            with self.subTest(listed=listed):
                if not hasattr(self, 'base_commit'):
                    self.build('#!/bin/sh\ntest -f feature\n', tests=[listed])
                else:
                    value = self.definitions()
                    value['items'][0]['activation']['tests'] = [listed]
                    self.save(value)
                    self.git('add', '-A')
                    self.git('commit', '-qm', 'TEST relist', env=IDENT)
                    self.approve_all()
                result = self.sdlc('verify', 'r', env={'TMPDIR': str(self.temporary)})
                self.assertIn(refusal, result.stderr)
                self.assertEqual(outside.read_text(), 'true\n')

    def test_a_changed_test_named_file_is_inferred_when_none_is_listed(self):
        # 2026-12-02 Mac dogfood: a correct candidate failed verify only because "tests" was left out.
        (self.root / 'test_check.sh').write_text('true\n')
        self.build('#!/bin/sh\n. ./test_check.sh\n', script_at_base=True)
        (self.root / 'test_check.sh').write_text('test -f feature\n')
        self.git('commit', '-qam', 'TEST changed check', env=IDENT)
        self.approve_all()
        result, receipt = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt['red_at_base']['copied'], {'seed-1': ['test_check.sh']})
        log = (self.path / '04-test/output/test-log.md').read_text()
        self.assertIn('# seed-1: inferred changed tests test_check.sh', log)

    def test_a_changed_support_file_is_never_inferred(self):
        # A helper can fail at base for reasons the check does not test, so only test-named files are inferred.
        (self.root / 'tests').mkdir()
        (self.root / 'tests/conftest.sh').write_text('true\n')
        self.build('#!/bin/sh\n. ./tests/conftest.sh\n', script_at_base=True)
        (self.root / 'tests/conftest.sh').write_text('test -f feature\n')
        self.git('commit', '-qam', 'TEST changed helper', env=IDENT)
        self.approve_all()
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('names no file that is new since base', result.stderr)
        self.assertNotIn('inferred changed tests', (self.path / '04-test/output/test-log.md').read_text())

    def test_a_test_named_file_with_unchanged_content_is_not_inferred(self):
        # A mode-only change is not a changed test, so nothing is inferred and nobody is said to have listed it.
        (self.root / 'test_check.sh').write_text('test -f feature\n')
        self.build('#!/bin/sh\n. ./test_check.sh\n', script_at_base=True)
        (self.root / 'test_check.sh').chmod(0o755)
        self.git('commit', '-qam', 'TEST mode only', env=IDENT)
        self.approve_all()
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('names no file that is new since base', result.stderr)
        self.assertNotIn('lists test', result.stderr)

    def test_a_changed_test_not_listed_still_names_no_new_file(self):
        # `future` is not test-named, so verify infers nothing: the code under test never reaches the base.
        self.build('#!/bin/sh\ntest -f feature\n', script_at_base='#!/bin/sh\nexit 0\n')
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('names no file that is new since base ' + self.base_commit[:12]
                      + ' and its activation lists no changed test', result.stderr)
        self.assertEqual(receipt['result'], 'failed')

    def test_a_listed_test_unchanged_since_base_fails(self):
        self.build('#!/bin/sh\ntest -f feature\n', script_at_base=True, tests=['future'])
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('the test does not depend on the change because it lists test future, which is unchanged '
                      'since base ' + self.base_commit[:12], result.stderr)
        self.assertEqual(receipt['result'], 'failed')

    def test_activation_tests_outside_the_checkout_are_refused(self):
        self.build('#!/bin/sh\ntest -f feature\n', tests=['future'])
        for tests in [[], 'future', ['../future'], ['/tmp/future'], [3]]:
            with self.subTest(tests=tests):
                value = self.definitions()
                value['items'][0]['activation']['tests'] = tests
                self.save(value)
                result = self.sdlc('verify', 'r', env={'TMPDIR': str(self.temporary)})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Activation tests must list relative test file paths inside the checkout.',
                              result.stdout + result.stderr)

    def test_a_test_red_at_base_and_green_at_candidate_passes(self):
        self.build('#!/bin/sh\ntest -f feature\n')
        result, receipt = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'Base {self.base_commit[:12]}: seed-1 red at base, green at candidate.', result.stdout)
        self.assertEqual(receipt['result'], 'passed')
        self.assertEqual(receipt['seed_checks'], {'seed-1': 'proven'})
        self.assertEqual(receipt['red_at_base'], {'base': self.base_commit,
                                                  'seeds': ['seed-1 red at base, green at candidate'],
                                                  'copied': {'seed-1': ['future']}})
        log = (self.path / '04-test/output/test-log.md').read_text()
        self.assertIn(f'# seed-1 at base {self.base_commit}, with future from the candidate', log)

    def test_a_timeout_at_base_fails_the_seed_and_removes_the_export(self):
        self.build('#!/bin/sh\ntest -f feature || exec sleep 30\n')
        self.set_checks([PASSING], seed_timeout_seconds=1)
        result, receipt = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'Seed check failed: seed-1: it did not exit nonzero at base {self.base_commit[:12]} '
                      '(TimeoutExpired)', result.stderr)
        self.assertEqual(receipt['result'], 'failed')


class Probe(StageBase):
    """A reviewer's fault patch must make a runnable seed check fail (#206)."""
    bind = SeedChecks.bind
    approve_all = SeedChecks.approve_all
    definitions = SeedChecks.definitions
    save = SeedChecks.save
    build = RedAtBase.build
    checkout = RedAtBase.checkout

    def setUp(self):
        super().setUp()
        self.build('#!/bin/sh\ntest -f feature\n')
        value = self.definitions()
        value['items'][0]['failure_case'] = 'TEST a missing feature must not pass'
        self.save(value)
        self.git('add', '-A')
        self.git('commit', '-qm', 'TEST failure case', env=IDENT)
        self.approve_all()

    def patch(self, name, text):
        path = self.base / name
        path.write_text(text)
        return str(path)

    def probe(self, patch, env=None):
        before = self.checkout()
        result = self.sdlc('probe', 'r', 'seed-1', patch, env={'TMPDIR': str(self.temporary), **(env or {})})
        self.assertEqual(self.checkout(), before)
        self.assertEqual(list(self.temporary.iterdir()), [])
        return result

    def records(self):
        path = self.path / '04-test/output/probes.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def test_a_failure_case_is_accepted_and_verify_still_passes(self):
        result = self.sdlc('verify', 'r', env={'TMPDIR': str(self.temporary)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_check_that_fails_on_the_fault_catches_it(self):
        result = self.probe(self.patch('TEST-fault.diff', '--- a/feature\n+++ /dev/null\n@@ -1 +0,0 @@\n-TEST feature\n'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('seed-1 caught the fault', result.stdout)
        [record] = self.records()
        self.assertEqual((record['result'], record['files'], record['failure_case']),
                         ('caught', ['feature'], 'TEST a missing feature must not pass'))

    def test_a_check_that_passes_on_the_fault_misses_it_and_fails(self):
        result = self.probe(self.patch('TEST-fault.diff', '--- /dev/null\n+++ b/unrelated\n@@ -0,0 +1 @@\n+TEST\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Probe missed: seed-1 passes with the fault applied', result.stderr)
        self.assertEqual([r['result'] for r in self.records()], ['missed'])

    def test_a_patch_to_the_files_the_check_names_is_refused(self):
        result = self.probe(self.patch('TEST-fault.diff',
                                       '--- a/future\n+++ b/future\n@@ -1,2 +1,2 @@\n #!/bin/sh\n-test -f feature\n+false\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must change the code under test, not the files the check names: future', result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_patch_to_an_activation_test_is_refused(self):
        (self.root / 'helper').write_text('TEST helper\n')
        value = self.definitions()
        value['items'][0]['activation']['tests'] = ['helper']
        self.save(value)
        self.git('add', '-A')
        self.git('commit', '-qm', 'TEST activation test', env=IDENT)
        self.approve_all()
        result = self.probe(self.patch('TEST-fault.diff', '--- a/helper\n+++ b/helper\n@@ -1 +1 @@\n-TEST helper\n+TEST\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not the files the check names: helper', result.stderr)
        self.assertEqual(self.records(), [])

    def test_without_listed_tests_a_patch_to_a_test_named_file_is_refused(self):
        # Verify can infer any changed test-named file as this check's test, so a fault may not edit one.
        (self.root / 'test_helper.sh').write_text('TEST helper\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'TEST test-named helper', env=IDENT)
        self.approve_all()
        result = self.probe(self.patch('TEST-fault.diff',
                                       '--- a/test_helper.sh\n+++ b/test_helper.sh\n@@ -1 +1 @@\n-TEST helper\n+TEST\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not the files the check names: test_helper.sh', result.stderr)
        self.assertEqual(self.records(), [])
        # A new test-named file is refused too: a failing test added by the patch fakes a catch.
        result = self.probe(self.patch('TEST-fault.diff', '--- /dev/null\n+++ b/test_new.sh\n@@ -0,0 +1 @@\n+false\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not the files the check names: test_new.sh', result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_check_that_already_fails_clean_is_inconclusive_not_caught(self):
        # #208: a generated file in the working tree let the check pass; a clean export lacks it.
        self.git('rm', '-q', 'feature')
        self.git('commit', '-qm', 'TEST feature only in the working tree', env=IDENT)
        (self.root / 'feature').write_text('TEST generated\n')
        result = self.probe(self.patch('TEST-fault.diff', '--- /dev/null\n+++ b/unrelated\n@@ -0,0 +1 @@\n+TEST\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Probe inconclusive: seed-1 already fails on a clean export', result.stderr)
        log = (self.path / '04-test/output/probe-log.md').read_text()
        self.assertIn('without the fault', log)
        self.assertNotIn('with the fault in', log)  # The patched run never starts.
        self.assertEqual([r['result'] for r in self.records()], ['inconclusive'])

    def test_a_refused_patch_is_refused_before_the_control_runs(self):
        self.git('rm', '-q', 'feature')
        self.git('commit', '-qm', 'TEST failing control', env=IDENT)
        result = self.probe(self.patch('TEST-fault.diff', 'diff --git a/future b/future\nold mode 100755\nnew mode 100644\n'))
        self.assertIn('not the files the check names: future', result.stderr)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.path / '04-test/output/probe-log.md').read_text().count('without the fault'))

    def test_a_rename_of_a_file_the_check_names_is_refused(self):
        result = self.probe(self.patch('TEST-fault.diff', 'diff --git a/future b/moved\nsimilarity index 100%\n'
                                       'rename from future\nrename to moved\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not the files the check names: future', result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_mode_change_to_a_file_the_check_names_is_refused(self):
        result = self.probe(self.patch('TEST-fault.diff', 'diff --git a/future b/future\nold mode 100755\nnew mode 100644\n'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not the files the check names: future', result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_build_step_session_cannot_probe(self):
        result = self.probe(self.patch('TEST-fault.diff', '--- a/feature\n+++ /dev/null\n@@ -1 +0,0 @@\n-TEST feature\n'),
                            env={'TINK_SDLC_STEP_SESSION': '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('A build step session cannot probe its own checks', result.stderr)
        self.assertEqual(self.records(), [])
