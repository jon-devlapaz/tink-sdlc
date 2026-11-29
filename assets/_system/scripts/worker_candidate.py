"""Opt-in, step-bound verification of the commit submitted by the admitted worker.

The worker submits under its admission credential. A separate local process checks that commit
in a detached checkout. Reading status never launches a check or accepts a human judgment.
"""
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace


COMMIT = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
PROOF = ('passed', 'awaiting-attestation')
FINISHED = (*PROOF, 'failed', 'interrupted', 'cancelled', 'no-candidate')


def outputs(contract, head):
    if not isinstance(head, str) or not COMMIT.fullmatch(head):
        raise ValueError('A submitted candidate needs its full commit SHA.')
    directory = contract.parent / (contract.stem + '-candidates') / head
    if directory.resolve() != directory:
        raise ValueError('Candidate evidence must stay inside the step folder.')
    return directory


def definition(runtime, path):
    """Only approved run inputs, never the mutable source tree in the build checkout."""
    runtime.ready(path)
    lock = path / 'test-lock.json'
    return {'stages': {str(n): runtime.inputs(path, n) for n in runtime.stages(path)},
            'marks': runtime.manual_marks(path), 'test_lock': runtime.digest(lock.read_bytes()) if lock.is_file() else None}


def grant(runtime, run):
    # An exact activation of a pre-approved provisional command does not change what may execute.
    policy, review = runtime.checked_policy()
    bound_seed = runtime.require_run(run).get('seed_contract') or {}
    return {'policy': runtime.digest(policy), 'review': runtime.digest(review) if review else None,
            'checklist': runtime.checklist_digest(run), 'seed': bound_seed.get('sha256'),
            'seed_definitions': bound_seed.get('definitions_sha256'), 'departures': runtime.seed_departures(run)}


def observer_alive(contract):
    try:
        fd = os.open(contract.with_suffix('.verification-lock'), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def view(runtime, contract, record):
    try:
        if record.get('run_id') != runtime.require_run(contract.parent.parent)['run_id'] or record.get('checkout') != str(runtime.ROOT):
            raise ValueError('The worker submission belongs to a different run or checkout.')
        item = record['candidate_verification']
        state = item['state']
        if state not in ('waiting', 'submitted', 'running', *FINISHED):
            raise ValueError('Unrecognized candidate verification state.')
        if state == 'running' and not observer_alive(contract):
            return {'state': 'interrupted', 'commit': item.get('commit'), 'reason': 'The verification observer stopped; inspect its log.'}
        result = {key: item[key] for key in ('state', 'commit', 'reason') if key in item}
        if head := item.get('commit'):
            if not record.get('session') or item.get('session') != record['session']:
                raise ValueError('The submitted commit belongs to a different worker session.')
            directory = outputs(contract, head)
            result['checkout'] = str(runtime.ROOT)
            if state in (*PROOF, 'failed'):
                receipt = runtime.read_json(runtime.regular_evidence(directory / 'verification.json'))
                if runtime.digest(runtime.encoded(receipt)) != item.get('receipt_digest'):
                    raise ValueError('The recorded worker verification receipt changed.')
                if state in PROOF:
                    if receipt.get('result') != state or receipt.get('candidate', {}).get('head') != head:
                        raise ValueError('The receipt does not identify the submitted commit.')
                    if item.get('definitions') != definition(runtime, contract.parent.parent):
                        raise ValueError('Approved inputs changed after this worker submitted its commit.')
                log = directory / 'test-log.md'
                if log.exists():
                    runtime.regular_evidence(log)
                    if receipt.get('log') and receipt['log'] != runtime.digest(log.read_bytes()):
                        raise ValueError('The recorded worker check log changed.')
                    result['log'] = str(log.relative_to(runtime.ROOT))
                elif state in PROOF:
                    raise ValueError('The worker check log is missing.')
                result['receipt'] = receipt
        return result
    except (ValueError, OSError, TypeError, KeyError) as error:
        return {'state': 'interrupted', 'reason': str(error)}


def bound(runtime, contract, run_id):
    record = runtime.read_json(runtime.regular_evidence(contract))
    run = contract.parent.parent
    if (runtime.require_run(run)['run_id'] != run_id or record.get('run_id') != run_id
            or record.get('checkout') != str(runtime.ROOT) or record.get('verify_worker_commit') is not True):
        raise ValueError('Verification needs the authorized step in its original build checkout.')
    return record


def submit(runtime, contract, head):
    run = contract.parent.parent
    run_id = runtime.require_run(run)['run_id']
    outputs(contract, head)
    token = os.environ.get('TINK_SDLC_STEP_TOKEN', '')
    with runtime.locked(run / '.writer-lock', timeout=65):
        record = bound(runtime, contract, run_id)
        if (os.environ.get('TINK_SDLC_STEP_SESSION') != '1' or not token
                or os.environ.get('TINK_SDLC_STEP_CONTRACT') != str(contract)
                or not hmac.compare_digest(runtime.digest(token.encode()), record.get('submission_token_hash', ''))
                or record.get('state') != 'active' or runtime.newest_step(run) != contract.stem):
            raise ValueError('Only the currently admitted worker can submit a candidate for this step.')
        if (head != runtime.git('rev-parse', 'HEAD').decode().strip() or head == record['start_head']
                or runtime.run_git(runtime.ROOT, 'merge-base', '--is-ancestor', record['start_head'], head).returncode):
            raise ValueError('Submit the current committed descendant of this worker’s starting commit.')
        if not runtime.git('diff', '--name-only', record['start_head'], head, '--', '.', ':(exclude)runs'):
            raise ValueError('The worker commit contains no project source change.')
        item = record['candidate_verification']
        if item['state'] == 'cancelled':
            raise ValueError('This step cancelled its verification grant.')
        definitions = definition(runtime, run)
        if grant(runtime, run) != record['verification_grant']:
            raise ValueError('The approved checks or project policy changed after verification was authorized.')
        if item.get('commit') != head:
            if runtime.cap_stop(record, contract) or runtime.cap_record(record, contract, '.cap-stopping'):
                raise ValueError('The response cap stopped this worker before it submitted this commit.')
            if item['state'] in ('running', 'submitted'):
                raise ValueError('Wait for the previous submitted candidate to finish checking.')
            if (outputs(contract, head) / 'verification.json').exists():
                raise ValueError('This commit already has an earlier verification attempt.')
            record['candidate_verification'] = {'state': 'submitted', 'commit': head,
                                                'session': record['session'], 'definitions': definitions}
            runtime.write_json(contract, record)
        elif item['definitions'] != definitions:
            raise ValueError('The approved inputs changed since this candidate was submitted.')
    # This wait belongs to the worker; the check does not. Its process can stop here at the cap.
    config = runtime.checks_config()
    items = runtime.load_checklist(run) or []
    limits = sum(x['timeout_seconds'] for x in config['checks'])
    limits += sum(2 * runtime.configured(x, config['seed_timeout_seconds'])['timeout_seconds'] for x in items if 'check' in x)
    setup = runtime.checkout_setup()
    deadline = time.monotonic() + 180 + limits + (setup['timeout_seconds'] if setup else 0)
    startup = time.monotonic() + 5
    while True:
        result = view(runtime, contract, bound(runtime, contract, run_id))
        if result['state'] in FINISHED:
            if result['state'] not in PROOF:
                raise ValueError(result.get('reason', 'Worker candidate verification did not pass.'))
            print(json.dumps(result))
            return
        if time.monotonic() >= startup and not observer_alive(contract):
            raise ValueError('The verification observer stopped. Inspect the step and run verify-submitted to recover.')
        if time.monotonic() >= deadline:
            raise ValueError('The check exceeded its waiting allowance. Inspect the step before retrying.')
        time.sleep(.25)


def observe(runtime, contract):
    run = contract.parent.parent
    # An independent group survives the TUI closing or a cap killing the worker's command group.
    with contract.with_suffix('.verification.log').open('ab') as log:
        subprocess.Popen([sys.executable, str(runtime.__file__), 'step', run.name, contract.stem, 'verify-submitted'],
                         cwd=runtime.ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def verify(runtime, contract, item):
    """Use the existing verifier at an immutable source revision, retaining the run's own approved definitions."""
    root = runtime.ROOT
    run = contract.parent.parent
    head = item['commit']
    approved = runtime.read_json(contract)['verification_grant']
    def permitted():
        current = runtime.read_json(contract)
        if (current.get('verification_cancelled') or current.get('verify_worker_commit') is not True
                or current.get('candidate_verification', {}).get('commit') != head):
            raise ValueError('This step no longer authorizes another check.')
    directory = outputs(contract, head)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='sdlc-worker-verify-') as parent:
        checkout = Path(parent).resolve() / 'source'
        # Share immutable Git objects, never the worker's index, worktree registry or policy ref.
        base = runtime.policy_base()
        runtime.git('clone', '--local', '--shared', '--no-checkout', '--no-tags', '--', str(root), str(checkout))
        ref = 'refs/heads/sdlc-verification-base'
        for operation in (('update-ref', ref, base), ('config', '--local', 'sdlc.policyBaseRef', ref),
                          ('checkout', '--detach', head)):
            result = runtime.run_git(checkout, *operation)
            if result.returncode:
                raise ValueError('Could not prepare the isolated Git checkout: ' + runtime.git_line(result))
        if (checkout / 'runs').resolve() != checkout / 'runs':
            raise ValueError('The candidate has an invalid run-evidence folder.')
        copied = checkout / run.relative_to(root)
        if copied.resolve() != copied:
            raise ValueError('The candidate run folder is not a physical folder.')
        # A candidate commit cannot supply its own grant, decisions, marks or receipt.
        if copied.exists():
            shutil.rmtree(copied)
        def ignored(path, files):
            if Path(path) == run:
                return {'steps', '.writer-lock'} & set(files)
            if Path(path) == run / '04-test' / 'output':
                return {'verification.json', 'test-log.md'} & set(files)
            return set()
        with runtime.locked(run / '.writer-lock'):
            if definition(runtime, run) != item['definitions']:
                raise ValueError('The authorized definitions changed before verification.')
            shutil.copytree(run, copied, symlinks=True, ignore=ignored)
        if any(p.is_symlink() for p in copied.rglob('*')):
            raise ValueError('The verification run records must not include symlinks.')
        # This supervisor is a separate single-threaded process; ordinary Verify is unchanged.
        runtime.ROOT = checkout
        try:
            if grant(runtime, copied) != approved or definition(runtime, copied) != item['definitions']:
                raise ValueError('The committed candidate does not match the approved verification definitions and policy.')
            policy, _ = runtime.checked_policy()
            permitted()
            setup = runtime.checkout_setup(policy)
            if setup:
                if error := runtime.run_setup(setup, checkout):
                    raise ValueError(error)
                changed = runtime.candidate_dirty(run.name)
                if changed or runtime.git('rev-parse', 'HEAD').decode().strip() != head:
                    raise ValueError('The approved setup changed the submitted project source: ' + ', '.join(changed or ['HEAD']))
            if definition(runtime, copied) != item['definitions']:
                raise ValueError('The committed checkout does not have the approved stage definitions.')
            receipt_path, log_path = runtime.verification_files(copied)
            try:
                runtime.verify(SimpleNamespace(run=run.name), before_check=permitted)
            except ValueError as error:
                receipt = runtime.read_json(receipt_path) if receipt_path.is_file() else {}
                if not (receipt.get('result') == 'awaiting-attestation' and receipt.get('error') == str(error)):
                    raise
            finally:
                if log_path.is_file():
                    runtime.write_bytes(directory / 'test-log.md', runtime.regular_evidence(log_path).read_bytes())
                if receipt_path.is_file():
                    runtime.write_bytes(directory / 'verification.json', runtime.regular_evidence(receipt_path).read_bytes())
        finally:
            runtime.ROOT = root


def publish(runtime, contract, record, receipt, error):
    run = contract.parent.parent
    active = record['candidate_verification']
    directory = outputs(contract, active['commit'])
    file = directory / 'verification.json'
    try:
        same_inputs = definition(runtime, run) == active['definitions']
    except (OSError, ValueError, TypeError) as problem:
        same_inputs = False
        error = str(problem)
    log = directory / 'test-log.md'
    if receipt.get('result') in PROOF and (not log.is_file() or
            runtime.digest(runtime.regular_evidence(log).read_bytes()) != receipt.get('log')):
        error = 'The completed check has no matching log.'
    if (receipt.get('result') in PROOF and receipt.get('candidate', {}).get('head') == active['commit']
            and not error
            and same_inputs):
        active.update(state=receipt['result'])
    else:
        error = error or receipt.get('error') or 'Checks did not prove the submitted commit with current inputs.'
        receipt.update(result='failed', error=error, checked_commit=active['commit'])
        log = directory / 'test-log.md'
        if not log.is_file():
            runtime.write_bytes(log, (error + '\n').encode())
        receipt['log'] = runtime.digest(runtime.regular_evidence(log).read_bytes())
        runtime.write_json(file, receipt)
        active.update(state='failed', reason=error)
    active['receipt_digest'] = runtime.digest(runtime.encoded(receipt))
    runtime.write_json(contract, record)


def reconcile(runtime, contract, run_id):
    """One verifier per step. Explicit recovery never silently reruns an interrupted project command."""
    run = contract.parent.parent
    lock = contract.with_suffix('.verification-lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+b') as observer:
        try:
            fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('This step already has a verification observer.')
            return
        while True:
            with runtime.locked(run / '.writer-lock', timeout=65):
                record = bound(runtime, contract, run_id)
                item = record['candidate_verification']
                state = item['state']
                if record['state'] not in ('active', 'completed', 'stopped'):
                    raise ValueError('Verification recovery needs a step with a confirmed worker admission.')
                if state == 'cancelled' or record.get('verification_cancelled'):
                    return
                if runtime.newest_step(run) != contract.stem:
                    return
                if state == 'running':
                    saved = outputs(contract, item['commit']) / 'verification.json'
                    receipt = runtime.read_json(runtime.regular_evidence(saved)) if saved.is_file() else {}
                    if receipt.get('result') in (*PROOF, 'failed'):
                        publish(runtime, contract, record, receipt, '')
                    else:
                        item.update(state='interrupted', reason='Verification was interrupted; no check was run again.')
                        runtime.write_json(contract, record)
                    return
                if state == 'submitted':
                    item['state'] = 'running'
                    runtime.write_json(contract, record)
                else:
                    ended = record['state'] in ('completed', 'stopped')
                    if record['state'] == 'active':
                        if runtime.cap_stop(record, contract):
                            ended = True
                        else:
                            # A retained provider connection can outlive a normally ended turn.
                            try:
                                answer = runtime.step_adapter(record, 'finished', contract)
                            except (OSError, ValueError, subprocess.SubprocessError):
                                answer = {}
                            group = record.get('process_group')
                            ended = (answer.get('finished') or (answer.get('response_cap_reached')
                                     and isinstance(group, int) and not runtime.group_alive(group)))
                            if not answer and isinstance(group, int) and not runtime.group_alive(group):
                                item.update(state='interrupted', reason='Worker exited without a confirmed turn or cap stop.')
                                runtime.write_json(contract, record)
                                return
                    if ended:
                        # An ended turn cannot supply a later commit. An explicit Resume issues a fresh credential.
                        record.pop('submission_token_hash', None)
                        if state == 'waiting':
                            item.update(state='no-candidate', reason='The worker ended without submitting a commit.')
                        runtime.write_json(contract, record)
                        return
            if state != 'submitted':
                time.sleep(1)
                continue
            error = ''
            directory = outputs(contract, item['commit'])
            try:
                verify(runtime, contract, item)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as problem:
                error = str(problem)
            with runtime.locked(run / '.writer-lock', timeout=65):
                record = bound(runtime, contract, run_id)
                active = record['candidate_verification']
                if active.get('state') != 'running' or active.get('commit') != item['commit']:
                    return
                file = directory / 'verification.json'
                receipt = runtime.read_json(runtime.regular_evidence(file)) if file.is_file() else {}
                publish(runtime, contract, record, receipt, error)
