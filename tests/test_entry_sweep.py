"""Recovery through the go CLI with synthetic Orca, GitHub and deployment."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import _helpers_remote_dispatch as test_remote_dispatch
from tests import test_claude_cloud, test_s1b_go as go
from workro import cli, entry, entry_sweep, host_reservations, notify, orca_remote, remote_dispatch, ship
from workro.ledger import Ledger

REPO = go.REPO
WAIT_SECONDS = 120


def age(path):
    os.utime(path, (1, 1))


_DRIVER = """
import os, signal, subprocess, sys
from workro import cli, entry_ship
cli._scan_soon = lambda env: None
stage = sys.argv.pop(1)
def interrupt(*args):
    os.kill(os.getpid(), signal.SIGKILL)
if stage == 'signature':
    entry_ship._sleep = interrupt
if stage == 'deploy':
    cli._GoDeps.deploy = interrupt
run = subprocess.run
def fast_poll(cmd, *args, **kwargs):
    if len(cmd) > 2 and str(cmd[2]).endswith('/bin/workro-run'):
        cmd = [*cmd, '--poll-interval', '0.05']
    return run(cmd, *args, **kwargs)
subprocess.run = fast_poll
sys.exit(cli.main())
"""


class SweepKillTests(go.GoEndToEndTests):
    def _until(self, done):
        limit = time.monotonic() + WAIT_SECONDS
        while not done():
            if time.monotonic() >= limit:
                self.fail(self.log.read_text() + ''.join(p.read_text() for p in self.state.glob('entry/*/resume.log')))
            time.sleep(0.025)

    def _recover(self, stage):
        go.GoDeployCheckoutTests._arm(self)
        self.log = self.root / 'go.log'
        hold = self.root / 'hold-writer'
        if stage in ('writer', 'survivor'):
            hold.touch()
        if stage != 'signature':
            (self.root / 'signed').touch()
        order = '\n'.join(go.GoOrderPassTests.ORDER)
        env = dict(os.environ, PYTHONPATH=str(go.ROOT_TREE / 'src'))
        with self.log.open('w') as output:
            proc = subprocess.Popen([sys.executable, '-B', '-c', _DRIVER, stage, 'go', order, '--repo', REPO],
                                    env=env, cwd=self.root, start_new_session=True, stdout=output, stderr=output)

        def alive(process):
            try:
                os.killpg(process.pid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                # macOS may deny the probe while a process group is exiting.
                return bool(test_remote_dispatch.RunWaitProcessGroupBase._live_members(self, process.pid))

        def cleanup(process):
            if alive(process):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=WAIT_SECONDS)
            self._until(lambda: not alive(process))

        self.addCleanup(cleanup, proc)
        if hold.exists():
            self._until(lambda: (self.root / 'polling-writer').exists() or proc.poll() is not None)
            self.assertIsNone(proc.poll(), self.log.read_text())
            if stage == 'survivor':
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        self._until(lambda: proc.poll() is not None)
        self.assertEqual(proc.returncode, -signal.SIGKILL, self.log.read_text())
        journal, = self.state.glob('entry/*/journal.json')
        directory = journal.parent
        ledger = directory / 'engine/ledger.jsonl'
        self.assertEqual(json.loads(journal.read_text())['status'], 'running')
        if stage == 'survivor':
            age(journal)
            age(ledger)
            self.assertTrue(alive(proc))
            self.assertEqual(self._go('--sweep', '--repo', REPO)[:2], (0, {}))
            self.assertFalse((directory / 'resumes.json').exists())
            self.assertFalse((directory / 'resume.log').exists())
        hold.unlink(missing_ok=True)
        self._until(lambda: not alive(proc))
        if stage == 'signature':
            self.assertEqual(self._signature_counts(self._gh_state()), {'7': 1})
            self._sign()
        elif stage == 'deploy':
            receipt, = directory.glob('deploy-*.json')
            self.assertEqual(receipt.read_bytes(), b'')
            self.assertEqual(self._gh_state()['merges'], 1)
        elif stage == 'writer':
            self.assertIn('"submit"', ledger.read_text())
            self.assertNotIn('"pr_opened"', ledger.read_text())
        age(journal)
        age(ledger)
        self._write_pointer(self.engine_sha_2)
        children = []
        popen = subprocess.Popen

        def capture(cmd, *, env, **kwargs):
            # The resumed driver must not leave a scan of its own behind.
            env = dict(env, PYTHONPATH=str(go.ROOT_TREE / 'src'))
            child = popen([sys.executable, '-B', '-c', _DRIVER, 'resume', *cmd[1:]], env=env, **kwargs)
            children.append(child)
            self.addCleanup(cleanup, child)
            return child

        os.environ['ORCA_AGENT_SESSION_ID'] = 'sweeper-2'
        os.environ['ORCA_AGENT_SESSION_SPAWN_TOKEN'] = 'tok-sweep'
        with mock.patch.object(subprocess, 'Popen', capture):
            rc, doc, _, err = self._go('--sweep', '--repo', REPO)
        self.assertEqual((rc, doc), (0, {directory.name: 'resume'}), err)
        resumed, = children
        self._until(lambda: resumed.poll() is not None)
        self.assertEqual(resumed.returncode, 0, (directory / 'resume.log').read_text())
        done = json.loads(journal.read_text())
        self.assertEqual((done['status'], done['reason'], done['engine_commit']), ('done', 'ok', self.engine_sha))
        self.assertEqual(done['hosts'][0]['commit'], self._gh_state()['prs']['7']['merge_commit_sha'])
        self.assertEqual((len(self._orca_starts()), len(self._gh_state()['prs']), self._gh_state()['merges']), (2, 1, 1))
        self.assertEqual(json.loads((directory / 'notify.json').read_text())['outcome'], 'sent')

    def test_writer(self):
        self._recover('writer')

    def test_signature(self):
        self._recover('signature')

    def test_deploy(self):
        self._recover('deploy')

    def test_surviving_workro_run(self):
        self._recover('survivor')


for _name in dir(go.GoEndToEndTests):
    if _name.startswith('test_'):
        setattr(SweepKillTests, _name, None)


class SweepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state, self.cfg = self.root / 'other state', self.root / 'config'
        self.directory = self.state / 'entry' / 'example'
        self.engine = self.directory / 'engine'
        self.engine.mkdir(parents=True)
        self.journal = self.directory / 'journal.json'
        self.record = self.directory / 'resumes.json'
        self.ledger = self.engine / 'ledger.jsonl'
        self.env = dict(HOME=str(self.root), PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                        WORKRO_CONFIG_DIR=str(self.cfg),
                        WORKRO_STATE_DIR=str(self.root / 'caller'), WORKRO_DEPLOY_ROOT='other',
                        ORCA_AGENT_SESSION_ID='caller', ORCA_AGENT_SESSION_SPAWN_TOKEN='synthetic')
        self.doc = dict(run=self.directory.name, auto_resume=True, repo=REPO, phase='drive', status='running',
                        state_dir=str(self.engine), checkout=str(self.root), reason='', next_command='',
                        children=[], merges={}, hosts=[], deferred=[], origin='starter')
        self.save()
        self.patch(mock.patch.dict(os.environ, self.env, clear=True))
        host_reservations.register_state_dir(self.engine)
        self.send = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b'{"ok":true}'))
        orca = SimpleNamespace(run=self.send, TimeoutExpired=subprocess.TimeoutExpired)
        self.patch(mock.patch.object(notify, 'subprocess', orca))
        self.popen = subprocess.Popen
        self.launch = self.patch(mock.patch.object(subprocess, 'Popen'))
        self.patch(mock.patch.object(cli._GoDeps, 'landing', return_value=None))
        self.scan_soon = self.patch(mock.patch.object(cli, '_scan_soon'))

    def patch(self, patch):
        self.addCleanup(patch.stop)
        return patch.start()

    def save(self, **changes):
        entry._write_json(self.journal, dict(self.doc, **changes))
        age(self.journal)

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        return rc, json.loads(out.getvalue().splitlines()[-1]), err.getvalue()

    def sweep(self):
        rc, results, err = self.command('go', '--sweep', '--repo', REPO)
        self.assertEqual(rc, 0, err)
        return results.get(self.directory.name)

    def resume(self):
        self.assertEqual(self.sweep(), 'resume')
        cmd, options = self.launch.call_args
        with mock.patch.dict(os.environ, options['env'], clear=True):
            return self.command(*cmd[0][1:])

    def crash(self):
        with mock.patch.object(entry, '_run', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.resume()
        return json.loads(self.record.read_text())['count']

    def test_environment_and_state_root(self):
        self.assertEqual(self.sweep(), 'resume')
        args, kw = self.launch.call_args
        self.assertEqual(args[0][1:6], ['--state-dir', str(self.state), 'go', '--resume', self.directory.name])
        self.assertTrue(kw['start_new_session'])
        self.assertEqual(Path(kw['stdout'].name).parent, self.directory)
        self.assertEqual(kw['env'], {k: self.env[k] for k in ('HOME', 'PATH', 'WORKRO_CONFIG_DIR', *cli.ORCA_SESSION_ENV)})
        self.assertFalse(self.record.exists())
        self.save(phase='ship')
        self.assertEqual(self.resume()[0], 0)
        argv, = self.send.call_args.args
        self.assertIn('orca_session_id:starter', argv)
        self.assertEqual(self.send.call_args.kwargs['env'], kw['env'])

    def start_run(self):
        with mock.patch.object(entry, 'start', return_value=entry._refused('handoff', 'new_run')) as start:
            _, result, err = self.command('go', 'new', '--repo', REPO)
        self.assertEqual(result['reason'], 'new_run')
        start.assert_called_once()
        return err

    def test_automatic_sweep_precedes_new_start(self):
        # No scan runs in the foreground of a start any more.
        self.save(reason='head_moved', status='refused', origin=None)
        self.assertEqual(self.start_run(), '')
        self.assertFalse((self.directory / 'sweep-notified').exists())
        self.launch.assert_not_called()

    def test_same_session_sweep_prints_report_on_stderr(self):
        self.save(reason='head_moved', status='refused', origin='caller')
        rc, results, err = self.command('go', '--sweep', '--repo', REPO)
        self.assertEqual(rc, 0)
        self.assertEqual(results.get(self.directory.name), 'head_moved')
        self.send.assert_not_called()
        report = (self.directory / 'report.md').read_text(encoding='utf-8')
        self.assertTrue(err.startswith(report), err)
        self.assertIn('workro go: example head_moved', err)
        record = json.loads((self.directory / 'notify.json').read_text(encoding='utf-8'))
        self.assertEqual(record['outcome'], 'same_session')

    def test_same_session_and_wait_once(self):
        with mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            for reason in ('awaiting_files', 'awaiting_signature'):
                self.save(status='waiting', reason=reason, origin='caller')
                with mock.patch.object(entry, '_run', return_value=dict(entry._refused('drive', reason), status='waiting')):
                    for _ in range(4):
                        self.assertEqual(self.resume()[0], 20)
                        self.assertIn(reason, (self.directory / 'report.md').read_text())
                        clock.return_value += 60
        self.assertEqual(self.send.call_count, 0)
        record = json.loads((self.directory / 'notify.json').read_text())
        self.assertEqual(record['outcome'], 'failed')
        self.assertIn('origin_is_caller', record['error'])
        self.assertEqual(json.loads(self.record.read_text())['count'], 0)

    def test_signature_poll_reports_wait_before_timeout(self):
        head = 'a' * 40
        self.save(phase='ship', children=[dict(pr=7, head=head, risk='normal')])
        pull = dict(state='open', merged=False, head=dict(sha=head))
        with mock.patch.object(cli._GoDeps, 'pull', return_value=pull), \
                mock.patch.object(cli.signature_request, 'request_signature', return_value=dict(state='awaiting_signature')), \
                mock.patch.object(cli.entry_ship, '_sleep', side_effect=KeyboardInterrupt), \
                mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            for _ in range(2):
                with self.assertRaises(KeyboardInterrupt):
                    self.resume()
                self.assertEqual(json.loads(self.record.read_text())['count'], 0)
                self.assertIn('awaiting_signature', (self.directory / 'report.md').read_text())
                clock.return_value += 60
        self.send.assert_called_once()

    def test_handoff(self):
        self.save(phase='handoff')
        with mock.patch.object(cli._GoDeps, '_check_launch_config'), mock.patch.object(cli._GoDeps, 'run', autospec=True) as run:
            run.return_value = (0, json.dumps(dict(ok=True, result=dict(operationId='op', outcome=dict(sessionId='new')))), '')
            self.assertEqual(self.resume()[1]['reason'], 'handed_off:new')
            deps, argv = run.call_args.args
            self.assertTrue(set(cli.ORCA_SESSION_ENV).isdisjoint(deps.env))
            self.assertEqual(argv[:3], ['orca', 'agent', 'launch'])

    def test_missing_session(self):
        lane = dict(id='test', status='live', placement='local', entry='orca orchestration worker-start')
        entry._write_json(self.cfg / 'lanes.json', dict(lanes=[lane]))
        os.environ.pop('ORCA_AGENT_SESSION_SPAWN_TOKEN')
        self.assertEqual(self.sweep(), 'orca_session_env_missing')
        self.assertFalse(self.record.exists())
        self.launch.assert_not_called()

    def test_consent_repo_age_and_closed_reasons(self):
        self.save(repo='other/project')
        self.assertEqual(self.sweep(), 'repo_policy_missing')
        for changes in (dict(auto_resume=1), dict(status='waiting', reason='checks_timeout'),
                        dict(status='refused', reason='ship_refused: workro-ship: ship_busy extra'),
                        dict(phase='ship', status='refused', reason='checks_failed'), dict(status='done')):
            self.save(**changes)
            self.assertIsNone(self.sweep(), changes)
        self.doc.pop('auto_resume')
        self.save()
        self.assertIsNone(self.sweep())
        self.save(auto_resume=True)
        self.journal.touch()
        self.assertIsNone(self.sweep())
        age(self.journal)
        self.ledger.touch()
        self.assertIsNone(self.sweep())
        self.launch.assert_not_called()

    def test_live_driver_and_wave_locks_at_either_look(self):
        wave = self.directory / 'engine-w2'
        for parent in (self.directory, self.engine / 'batch-locks' / 'example', wave / 'runs' / 'child'):
            with cli._GoRunLock(parent, create=True):
                self.assertIsNone(self.sweep())
        locks = []
        with mock.patch.object(entry_sweep.time, 'sleep', side_effect=lambda _: locks.append(cli._GoRunLock(wave / 'runs' / 'new', create=True))):
            try:
                self.assertIsNone(self.sweep())
            finally:
                for lock in locks:
                    lock.__exit__()
        self.launch.assert_not_called()
        self.assertFalse(self.record.exists())

    def test_two_sweeps_count_one_winner(self):
        barrier = threading.Barrier(2, timeout=WAIT_SECONDS)
        starting = threading.Event()

        def launch(cmd, **kwargs):
            starting.set()
            barrier.wait()
            args = cli._build_parser().parse_args(cmd[1:])
            deps = cli._GoDeps(args, self.state, None, None, None, None)
            entry.resume(args.resume, state_root=self.state, deps=deps, auto_repo=args.auto_resume)

        def scan():
            args = cli._build_parser().parse_args(['go', '--sweep', '--repo', REPO])
            deps = cli._GoDeps(args, self.state, None, None, None, None)
            return entry_sweep.sweep(REPO, deps, 'workro', cli.orca_session_env_error)

        self.launch.side_effect = launch
        with mock.patch.object(entry, '_run', return_value=entry._refused('drive', 'pr_unverified')) as drive, \
                ThreadPoolExecutor(max_workers=2) as pool, contextlib.redirect_stderr(io.StringIO()):
            first = pool.submit(scan)
            self.assertTrue(starting.wait(WAIT_SECONDS))
            second = pool.submit(scan)
            self.assertEqual([first.result(WAIT_SECONDS), second.result(WAIT_SECONDS)], [{'example': 'resume'}] * 2)
        drive.assert_called_once()
        self.assertEqual(json.loads(self.record.read_text())['count'], 1)

    def test_stop_between_probe_and_launch(self):
        self.assertEqual(self.sweep(), 'resume')
        self.command('--state-dir', str(self.state), 'go', '--stop', 'example')
        with mock.patch.object(entry, '_run') as work:
            self.command(*self.launch.call_args.args[0][1:])
        work.assert_not_called()
        self.assertFalse(self.record.exists())

    def request_stop(self):
        rc, _, _ = self.command('--state-dir', str(self.state), 'go', '--stop', self.directory.name)
        self.assertEqual(rc, 0)

    def assert_stopped(self, phase):
        rc, result, err = self.resume()
        self.assertEqual(rc, 1, err)
        for doc in (result, json.loads(self.journal.read_text())):
            self.assertEqual((doc['phase'], doc['status'], doc['reason']), (phase, 'refused', 'stop_requested'))
        self.assertTrue((self.directory / 'stop').exists())

    def test_stop_during_file_wait(self):
        self.save(started_at=1, base_sha='a' * 40)
        blockers = {'earlier': ((), 'waiting for files')}

        def pause(seconds):
            if seconds == cli._GoDeps.wait_poll_interval:
                self.request_stop()

        with mock.patch.object(cli.entry_wait, '_find_blockers', side_effect=[blockers, blockers, {}]), \
                mock.patch.object(cli.time, 'sleep', side_effect=pause), mock.patch.object(entry, '_drive') as drive:
            self.assert_stopped('drive')
        drive.assert_not_called()
        (self.directory / 'stop').unlink()
        age(self.journal)
        self.assertIsNone(self.sweep())

    def test_stop_during_last_file_wait(self):
        self.save(started_at=1, base_sha='a' * 40)
        blockers = {'earlier': ((), 'waiting for files')}

        def pause(seconds):
            if seconds == cli._GoDeps.wait_poll_interval:
                self.request_stop()

        with mock.patch.object(cli.entry_wait, '_find_blockers', side_effect=[blockers, {}]), \
                mock.patch.object(cli.time, 'sleep', side_effect=pause), \
                mock.patch.object(cli._GoDeps, 'base_sha', return_value='b' * 40), \
                mock.patch.object(cli.entry_wait, '_recheck_after_wait', return_value=None) as recheck, \
                mock.patch.object(entry, '_drive') as drive:
            self.assert_stopped('drive')
        recheck.assert_not_called()
        drive.assert_not_called()

    def test_stop_during_signature_wait(self):
        head = 'a' * 40
        self.save(phase='ship', children=[dict(pr=7, head=head, risk='normal')])
        pending = dict(state='awaiting_signature')
        with mock.patch.object(cli._GoDeps, 'pull', return_value=dict(state='open', head=dict(sha=head))), \
                mock.patch.object(cli.signature_request, 'request_signature', side_effect=[pending, pending]), \
                mock.patch.object(cli.entry_ship, '_sleep', side_effect=lambda _: self.request_stop()) as pause, \
                mock.patch.object(cli._GoDeps, 'ship') as merge, mock.patch.object(cli._GoDeps, 'deploy') as deploy:
            self.assert_stopped('ship')
        pause.assert_called_once()
        merge.assert_not_called()
        deploy.assert_not_called()

    def test_stop_before_signed_ship_or_busy_retry(self):
        spec = self.directory / 'task.spec.json'
        entry._write_json(spec, dict(allowed_files=['src/example.py']))
        child = dict(pr=7, head='a' * 40, base_sha='b' * 40, risk='normal', spec=str(spec))
        pull = dict(state='open', head=dict(sha=child['head']))

        def busy(argv):
            self.assertFalse((self.directory / 'stop').exists())
            print(cli.entry_ship.SHIP_BUSY, file=sys.stderr)
            return 1

        for states, calls in ((['awaiting_signature', 'signed'], 0), (['signed'], 1)):
            self.save(phase='ship', children=[child])
            replies = [dict(state=state) for state in states]
            with self.subTest(states=states), \
                    mock.patch.object(cli._GoDeps, 'pull', return_value=pull), \
                    mock.patch.object(cli.signature_request, 'request_signature', side_effect=replies) as ask, \
                    mock.patch.object(cli.entry_ship, '_verdicts', return_value=['verdict.json']), \
                    mock.patch.object(cli.entry_ship, '_sleep', side_effect=lambda _: self.request_stop()) as pause, \
                    mock.patch.object(ship, 'main', side_effect=busy) as merge, \
                    mock.patch.object(cli._GoDeps, 'deploy') as deploy:
                self.assert_stopped('ship')
                pause.assert_called_once()
                self.assertEqual(ask.call_count, 1)  # The look after the stop asks for no signature.
                self.assertEqual(merge.call_count, calls)
                deploy.assert_not_called()
            (self.directory / 'stop').unlink()

    def by_hand(self, states, ships, pauses=(), commit='b' * 40, batch=None, monotonic=None):
        """Resume by hand. Return the outcome and the numbers of signature requests, calls of ship and deployments."""
        spec, stop, clock = self.directory / 'task.spec.json', self.directory / 'stop', [0]
        entry._write_json(spec, dict(allowed_files=['src/example.py']))
        child = dict(pr=7, head='a' * 40, base_sha='b' * 40, risk='normal', spec=str(spec))
        self.save(phase='ship', children=[child])
        if stop.exists():
            age(stop)  # The next stop then has another time, however coarse the clock of the file system is.
        pull = dict(state='open', head=dict(sha=child['head']))
        acts = dict(stop=self.request_stop, late=lambda: clock.append(cli.entry_ship.SIGNATURE_WAIT_SECONDS + 1),
                    merge=lambda: pull.update(state='closed', merged=True, merge_commit_sha=commit))
        ships, pauses = iter(ships), iter(pauses)

        def play(names):
            for name in names.split():
                acts[name]()

        def answer(argv):
            names, line = next(ships)
            play(names)
            print(line, file=sys.stderr)
            return int(bool(line))

        batch_patch = mock.patch.object(cli.entry_ship.ship_queue.Queue, 'batch', side_effect=batch) \
            if batch is not None else contextlib.nullcontext()
        with batch_patch, \
                mock.patch.object(cli._GoDeps, 'pull', side_effect=lambda *_: dict(pull)), \
                mock.patch.object(cli.signature_request, 'request_signature',
                                  side_effect=[dict(state=state) for state in states]) as ask, \
                mock.patch.object(cli.entry_ship, '_verdicts', return_value=['verdict.json']), \
                mock.patch.object(cli.entry_ship, '_monotonic', side_effect=monotonic or (lambda: clock[-1])), \
                mock.patch.object(cli.entry_ship, '_sleep', side_effect=lambda _: play(next(pauses))), \
                mock.patch.object(ship, 'main', side_effect=answer) as merge, \
                mock.patch.object(cli._GoDeps, 'deploy', return_value='ok') as deploy:
            _, result, _ = self.command('--state-dir', str(self.state), 'go', '--resume', self.directory.name)
        return result['status'], result['reason'], (ask.call_count, merge.call_count, deploy.call_count)

    def test_stop_ends_a_run_by_hand_before_its_merge(self):
        refusal = 'workro-ship: stop_requested'
        for states, ships, pauses, counts in (
                (['awaiting_signature'], [], ['stop'], (1, 0, 0)),
                (['signed'], [('', cli.entry_ship.SHIP_BUSY)], ['stop'], (1, 1, 0)),
                # The call of ship also outlasts the limit of the waits.
                (['awaiting_signature', 'signed'], [('late stop', refusal)], [''], (2, 1, 0))):
            with self.subTest(counts=counts):
                self.assertEqual(self.by_hand(states, ships, pauses), ('refused', 'stop_requested', counts))
        self.assertTrue((self.directory / 'stop').exists())
        self.assertEqual(self.by_hand(['signed'], [('merge', '')]), ('done', 'ok', (1, 1, 1)))

    def test_stop_after_the_merge_lets_a_run_by_hand_deploy(self):
        for commit, ships, pauses in (('b' * 40, [('merge stop', '')], []),
                                      ('c' * 40, [('', 'workro-ship: merge_unknown')], ['stop merge'])):
            with self.subTest(commit=commit):
                self.assertEqual(self.by_hand(['signed'], ships, pauses, commit), ('done', 'ok', (1, 1, 1)))

    def test_batch_stop_rechecks_pull_after_wait_deadline(self):
        batches = iter([{7: self.root / 'batch.json'}, {}])
        self.assertEqual(
            self.by_hand(['awaiting_signature', 'signed'],
                         [('late stop', 'workro-ship: member_stopped #7')], [''],
                         batch=lambda child: next(batches)),
            ('refused', 'stop_requested', (2, 1, 0)))

        batch_calls = [0]

        def batch_after_merge(child):
            batch_calls[0] += 1
            return {7: self.root / 'batch.json'} if batch_calls[0] == 1 else {}

        def monotonic():
            return cli.entry_ship.SIGNATURE_WAIT_SECONDS + 1 if batch_calls[0] > 1 else 0

        self.assertEqual(
            self.by_hand(['signed'], [('', 'workro-ship: merge_unknown')], ['stop merge'],
                         commit='c' * 40, batch=batch_after_merge, monotonic=monotonic),
            ('done', 'ok', (1, 1, 1)))

    def test_stop_before_deploy(self):
        head = 'a' * 40
        self.save(phase='ship', children=[dict(pr=7, head=head, risk='normal')])

        def merged(repo, pr):
            self.request_stop()
            return dict(head=dict(sha=head), merged=True, merge_commit_sha='b' * 40)

        with mock.patch.object(cli._GoDeps, 'pull', side_effect=merged), \
                mock.patch.object(cli.deploy_hosts, 'configured_hosts') as hosts:
            self.assert_stopped('ship')
        hosts.assert_not_called()

    def test_unconfirmed_deployment_is_resumed_until_done(self):
        head, merged = 'a' * 40, 'b' * 40
        self.save(phase='ship', status='refused', reason='host_unconfirmed', merges={'7': merged},
                  children=[dict(pr=7, head=head, risk='normal')])
        pull = dict(state='closed', head=dict(sha=head), merged=True, merge_commit_sha=merged)
        with mock.patch.object(cli._GoDeps, 'pull', return_value=pull), \
                mock.patch.object(cli._GoDeps, 'deploy', side_effect=['main_unconfirmed', 'ok']) as deploy, \
                mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            result = self.resume()[1]
            self.assertEqual((result['status'], result['reason']), ('refused', 'main_unconfirmed'))
            age(self.journal)
            clock.return_value += 59
            self.assertIsNone(self.sweep())
            clock.return_value += 1
            result = self.resume()[1]
            self.assertEqual((result['status'], result['reason']), ('done', 'ok'))
        self.assertEqual([call.args[:2] for call in deploy.call_args_list], [(REPO, merged)] * 2)

    def test_stop_before_first_phase(self):
        self.save(phase='handoff')
        write = entry._write_json

        def stop_after_record(path, doc):
            write(path, doc)
            if path == self.record:
                self.request_stop()

        with mock.patch.object(entry, '_write_json', side_effect=stop_after_record), \
                mock.patch.object(cli._GoDeps, '_handoff') as handoff:
            self.assert_stopped('handoff')
        handoff.assert_not_called()

    def test_stop_before_next_phase_then_resume_by_hand(self):
        self.save(started_at=1, base_sha='a' * 40)

        def finish_drive(*args, **kwargs):
            self.request_stop()
            return dict(phase='drive', status='done', reason='', next_command='', updates={})

        with mock.patch.object(entry, '_drive', side_effect=finish_drive), mock.patch.object(cli._GoDeps, '_ship') as ship_phase:
            self.assert_stopped('ship')
        ship_phase.assert_not_called()
        rc, result, err = self.command('--state-dir', str(self.state), 'go', '--resume', self.directory.name)
        self.assertEqual((rc, result['phase'], result['status']), (0, 'ship', 'done'), err)
        self.assertIn('stop file', err)
        self.assertTrue((self.directory / 'stop').exists())

    def test_manual_outcome_notifies_once_including_later_sweeps(self):
        self.save(phase='ship', children=[dict(pr=7, head='a' * 40, risk='normal')])
        with mock.patch.object(cli._GoDeps, 'pull', return_value=dict(state='open', head=dict(sha='b' * 40))):
            self.assertEqual(self.resume()[1]['reason'], 'head_moved')
        self.send.assert_called_once()
        self.assertIn('head_moved', (self.directory / 'report.md').read_text())
        age(self.journal)
        self.assertEqual(self.sweep(), 'head_moved')
        self.send.assert_called_once()

    def test_long_fifth_resume_ending_with_head_moved_is_not_stuck(self):
        self.save(phase='ship', children=[dict(pr=7, head='a' * 40, risk='normal')])

        def moved(repo, pr):
            clock.return_value += 1800
            return dict(state='open', head=dict(sha='b' * 40))

        with mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            for count, delay in enumerate((60, 300, 1500, 1800), 1):
                self.assertEqual(self.crash(), count)
                clock.return_value += delay
            with mock.patch.object(cli._GoDeps, 'pull', side_effect=moved):
                self.assertEqual(self.resume()[1]['reason'], 'head_moved')
            self.assertEqual(json.loads(self.record.read_text())['count'], 5)
            age(self.journal)
            self.assertEqual(self.sweep(), 'head_moved')
        self.send.assert_called_once()
        self.assertFalse((self.directory / 'stuck').exists())

    def test_stop_live_and_dead_then_manual_resume(self):
        self.ledger.write_text(json.dumps(dict(type='submit', node='pending-impl', status='submitted')) + '\n')
        age(self.ledger)
        for live in (False, True):
            with cli._GoRunLock(self.directory, create=False) if live else contextlib.nullcontext():
                before = self.journal.stat().st_mtime_ns
                rc, result, _ = self.command('--state-dir', str(self.state), 'go', '--stop', 'example')
                self.assertEqual((rc, result['live_writers']), (0, ['pending-impl']))
                self.assertEqual(self.journal.stat().st_mtime_ns, before)
            self.assertIsNone(self.sweep())
            with mock.patch.object(entry, '_run', return_value=entry._refused('drive', 'manual')):
                _, result, err = self.command('--state-dir', str(self.state), 'go', '--resume', 'example')
                self.assertEqual(result['reason'], 'manual')
                self.assertIn('stop', err)
            (self.directory / 'stop').unlink()
        self.launch.assert_not_called()

    def test_scan_records_the_stop_of_a_dead_run(self):
        report = self.directory / 'report.md'
        command = ['--state-dir', str(self.state), 'go', '--resume', self.directory.name]
        pins = dict(base_sha='a' * 40, engine_commit='b' * 40, engine_prepared=True)
        for changes, kept in ((dict(status='running'), pins),
                              (dict(status='waiting', reason='awaiting_signature', phase='ship'), pins),
                              # A resume after a wait for files must read main and the engine again.
                              (dict(status='waiting', reason='awaiting_files'),
                               dict(base_sha='', engine_commit='', engine_prepared=False))):
            with self.subTest(changes=changes):
                self.save(**pins, **changes)
                report.unlink(missing_ok=True)
                self.request_stop()
                before = self.journal.stat().st_mtime_ns
                self.assertIsNone(self.sweep())
                doc = json.loads(self.journal.read_text())
                self.assertEqual((doc['status'], doc['reason']), ('refused', 'stop_requested'))
                self.assertEqual(shlex.split(doc['next_command'])[1:], command)
                self.assertEqual({key: doc[key] for key in kept}, kept)
                self.assertEqual(self.journal.stat().st_mtime_ns, before)
                text = report.read_text()
                self.assertIn('stop_requested', text)
                self.assertIn('refused', text)
                written = self.journal.read_bytes(), self.journal.stat().st_ino, report.stat().st_mtime_ns
                self.assertIsNone(self.sweep())
                self.assertEqual((self.journal.read_bytes(), self.journal.stat().st_ino, report.stat().st_mtime_ns), written)
                with mock.patch.object(entry, '_run', return_value=entry._refused('drive', 'manual')) as work:
                    self.assertEqual(self.command(*command)[1]['reason'], 'manual')
                work.assert_called_once()
                # Without the stop file a scan still leaves the run to a person, also while its journal is recent.
                (self.directory / 'stop').unlink()
                recent = time.time() - 600
                os.utime(self.journal, (recent, recent))
                self.assertIsNone(self.sweep())
        self.send.assert_not_called()
        self.launch.assert_not_called()

    def test_retry_depends_on_the_refusal_not_the_task_name(self):
        recent = time.time() - 400
        for reason, action in (('dispatch example-impl failed (rc=1): stop_requested', None),
                               ('missing file: repair_stop_requested.spec.json', 'resume')):
            with self.subTest(reason=reason):
                self.save(status='refused', reason=reason, next_command='workro go --resume example')
                os.utime(self.journal, (recent, recent))
                self.assertEqual(self.sweep(), action)
        self.launch.assert_called_once()

    def test_failed_wait_notification_does_not_send_the_stop_report(self):
        self.save(status='waiting', reason='awaiting_files')
        failed = self.directory / 'notify.json'
        entry._write_json(failed, dict(outcome='failed'))
        now = time.time()
        os.utime(self.journal, (now - 600,) * 2)
        os.utime(failed, (now - 500,) * 2)
        self.request_stop()
        self.assertIsNone(self.sweep())
        self.assertEqual(json.loads(self.journal.read_text())['reason'], 'stop_requested')
        (self.directory / 'stop').unlink()
        self.assertEqual(self.command('go', '--sweep', '--check')[:2], (3, {}))
        self.assertIsNone(self.sweep())
        self.send.assert_not_called()
        self.launch.assert_not_called()

    def test_scan_keeps_the_record_of_a_live_or_ended_stopped_run(self):
        self.request_stop()
        for changes, held in ((dict(status='running'), True), (dict(status='done', phase='ship'), False),
                              (dict(status='refused', reason='writer_failed'), False)):
            with self.subTest(changes=changes):
                self.save(**changes)
                before = self.journal.read_bytes()
                with cli._GoRunLock(self.directory, create=False) if held else contextlib.nullcontext():
                    self.assertIsNone(self.sweep())
                self.assertEqual(self.journal.read_bytes(), before)
                self.assertFalse((self.directory / 'report.md').exists())
        # A split order that was stopped while it made this folder has written no journal.
        self.journal.unlink()
        self.assertIsNone(self.sweep())
        self.assertFalse(self.journal.exists())

    def test_driver_gets_the_time_of_an_old_stop(self):
        stop = self.directory / 'stop'
        engine = SimpleNamespace(checkout=self.root, commit='b' * 40)
        launch = engine, dict(os.environ, WORKRO_KNOWN_STOP='outer')
        ended = subprocess.CompletedProcess([], 1, '', 'workro-run: writer_failed')
        for old in (True, False):
            self.save(started_at=1, base_sha='a' * 40, risk='normal', engine_commit='b' * 40, engine_prepared=True,
                      specs=[], wave_specs=['task.json'])
            if old:
                stop.touch()
                os.utime(stop, ns=(7000, 7000))
            with self.subTest(old=old), mock.patch.object(cli._GoDeps, '_prepare_launch', return_value=launch), \
                    mock.patch.object(cli.intake_split, '_derive_split_data_level', return_value=('normal', None)), \
                    mock.patch.object(subprocess, 'run', return_value=ended) as run:
                _, result, err = self.command('--state-dir', str(self.state), 'go', '--resume', self.directory.name)
                self.assertEqual((result['phase'], result['reason']), ('drive', 'writer_failed'), err)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs['env']['WORKRO_KNOWN_STOP'],
                                 str(stop.stat().st_mtime_ns) if old else '')
            stop.unlink(missing_ok=True)

    def test_backoff_stuck_and_progress(self):
        with mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            self.assertEqual(self.crash(), 1)
            for count, delay in ((2, 60), (3, 300), (4, 1500), (5, 1800)):
                clock.return_value += delay - 1
                self.assertIsNone(self.sweep())
                clock.return_value += 1
                self.assertEqual(self.crash(), count)
            clock.return_value += 1799
            self.assertIsNone(self.sweep())
            clock.return_value += 1
            for _ in range(1):
                self.assertEqual(self.sweep(), 'stuck')
            clock.return_value += 1500
            self.assertEqual(self.sweep(), 'stuck')
            self.send.assert_called_once()
            self.assertTrue((self.directory / 'stuck').exists())
            self.ledger.write_text(json.dumps(dict(type='receipt', node='old-impl', status='failed', reason='operator_stopped')))
            age(self.ledger)
            clock.return_value += 60
            self.assertEqual(self.crash(), 1)

    def ship_record(self, phase):
        head = 'a' * 40
        self.save(phase='ship', children=[dict(head=head, pr=7)])
        folder = self.root / '.local/state/workro-ship' / ship.accept_core._canonical_sha256(REPO.lower())
        folder.mkdir(parents=True, exist_ok=True)
        binding = dict(repo=REPO, pr=7, main=head, heads=[head], tree=head, squash_tree=head, evidence='b' * 64)
        entry._write_json(folder / f'ship-{head}.json', dict(phase=phase, dispatch='a' * 32, binding=binding))

    def test_progress_in_ship_alone(self):
        self.ship_record('merging')
        with mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            self.assertEqual(self.crash(), 1)
            clock.return_value += 300
            self.assertEqual(self.crash(), 2)
            self.ship_record('complete')
            clock.return_value += 60
            self.assertEqual(self.crash(), 1)

    def test_ship_dispatch_with_matching_receipt(self):
        self.ship_record('dispatching')
        path, = self.root.glob('.local/state/workro-ship/*/ship-*.json')
        record = json.loads(path.read_text())
        entry._write_json(path.with_name('run-7.json'), dict(run_id=7, dispatch=record['dispatch'], binding=record['binding']))
        self.assertEqual(self.sweep(), 'resume')

    def test_busy_restores_prior_attempt_and_deployment_receipt_resets_it(self):
        with mock.patch.object(entry_sweep.time, 'time', return_value=1000) as clock:
            self.assertEqual(self.crash(), 1)
            previous = self.record.read_bytes()
            clock.return_value += 300
            with mock.patch.object(entry, '_run', return_value=entry._refused('ship', 'host_busy')):
                self.resume()
            self.assertEqual(json.loads(self.record.read_text()), dict(json.loads(previous), total=2))
            receipt = self.directory / ('deploy-' + 'a' * 40 + '.json')
            receipt.touch()
            self.assertEqual(self.crash(), 1)
            entry._write_json(receipt, {'fixture': {'reason': 'ok'}})
            clock.return_value += 59
            self.assertEqual(self.sweep(), 'resume')
            self.resume()
            self.assertEqual(json.loads(self.record.read_text())['count'], 1)

    def test_busy_spends_nothing(self):
        for total, busy in enumerate(('host_busy', 'ship_refused: workro-ship: ship_busy'), 1):
            self.save(status='refused', reason=busy)
            with mock.patch.object(entry, '_run', return_value=entry._refused('ship', busy)):
                self.assertEqual(self.resume()[1]['reason'], busy)
                record = json.loads(self.record.read_text())
                self.assertEqual((record['count'], record['total']), (0, total))

    @contextlib.contextmanager
    def dispatch_fixture(self, case):
        # Let the dispatch fixtures use local Git and their synthetic CLIs.
        with mock.patch.object(subprocess, 'Popen', self.popen):
            case.REPO = REPO
            case.setUp()
            try:
                case.state = str(self.engine)
                yield case
            finally:
                case.tearDown()

    def assert_unknown_launch(self):
        age(self.ledger)
        before = self.journal.read_bytes()
        for _ in range(2):
            self.assertEqual(self.sweep(), 'unknown_submitted')
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertFalse(self.record.exists())
        self.launch.assert_not_called()
        self.send.assert_called_once()

    def test_operator_override_does_not_settle_unknown_writer(self):
        writer = dict(node='task-impl', node_type='implement', attempt=1, fence=1, sample_ref='writer-attempt')
        ledger = Ledger(str(self.engine))
        ledger.append(dict(writer, type='unknown_submitted', state='unknown_submitted', status='needs_you'))
        ledger.append(dict(writer, type='worker_release', status='operator_override'))
        self.assert_unknown_launch()
        rc, result, _ = self.command('--state-dir', str(self.state), 'go', '--stop', self.directory.name)
        self.assertEqual((rc, result['live_writers']), (0, [writer['node']]))

    def test_ambiguous_cloud_dispatch_until_matching_receipt(self):
        with self.dispatch_fixture(test_claude_cloud.ClaudeCloudAdapterTests()) as case:
            go.write_exec(case.root / 'claude', '#!/bin/sh\necho "Submitted cloud task" >&2\n')
            config = case.config_dir / 'local-exec.json'
            doc = json.loads(config.read_text())
            doc['claude_cloud']['dispatch_script'] = str(go.ROOT_TREE / 'scripts/cloud/claude-cloud-dispatch.sh')
            entry._write_json(config, doc)
            case.intake_plan_claim()
            self.assertEqual(case.route_node()[0], 0)
            with mock.patch.dict(os.environ, PATH=str(case.root) + os.pathsep + os.environ['PATH']):
                rc, rows, err = case.invoke('dispatch', 'impl-1', '--spec-file', str(case.spec_file))
            self.assertEqual((rc, rows[0]['status'], rows[0]['slot_kept']), (1, 'unknown_submitted', True), err)
        ledger = Ledger(str(self.engine))
        events = ledger.read_events()
        self.assertEqual([event['type'] for event in events[-3:]], ['claim', 'submit', 'dispatch_unknown'])
        self.assertEqual(events[-1]['status'], 'submission_unknown')
        self.assert_unknown_launch()
        submit = events[-2]
        ledger.append(dict(type='receipt', node=submit['node'], node_type='implement', attempt=submit['attempt'],
                           fence=submit['fence'], sample_ref=submit['sample_ref'], state='completed', status='completed', exit_code=0))
        age(self.ledger)
        self.assertEqual(self.sweep(), 'resume')

    def test_paired_host_lost_submit_reply(self):
        ledger = Ledger(str(self.engine))
        with self.dispatch_fixture(test_remote_dispatch.RemoteAOrcaDispatchBase()) as case:
            result = remote_dispatch.execute_remote(
                case._make_record(), placement=orca_remote.PLACEMENT, ledger=ledger, config_dir=case.config_dir,
                runner=mock.Mock(side_effect=subprocess.TimeoutExpired('submit', 1)))
            self.assertEqual(result.reason, 'orca_submit_unknown')
        receipts = [event for event in ledger.read_events() if event['type'] == 'receipt']
        self.assertEqual([event['state'] for event in receipts], ['before_submit_point', 'failed'])
        self.assert_unknown_launch()
        completed = dict(receipts[-1], state='completed', status='completed', reason='ok', exit_code=0)
        ledger.append(dict(completed, fence=completed['fence'] + 1))
        self.assert_unknown_launch()
        ledger.append(completed)
        age(self.ledger)
        self.assertEqual(self.sweep(), 'resume')

    def test_unsettled_review_launches(self):
        ledger = Ledger(str(self.engine))
        observations = (dict(type='unknown_submitted', status='needs_you'),
                        dict(type='unknown_submitted', state='unknown_submitted', status='needs_you'),
                        dict(type='receipt', status='unknown'))
        for attempt, observation in enumerate(observations, 1):
            with self.subTest(observation=observation):
                review = dict(node='task-rev', node_type='review', attempt=attempt, fence=attempt, sample_ref=f'review-{attempt}')
                ledger.append(dict(review, **observation))
                self.assert_unknown_launch()
                ledger.append(dict(review, type='receipt', state='completed', status='completed', exit_code=0))
                age(self.ledger)
                self.assertEqual(self.sweep(), 'resume')
                self.launch.reset_mock()

    def test_manual_reasons_and_evidence(self):
        for reason in ('needs_human', 'head_moved', 'pr_not_open', 'deploy_by_hand', 'deploy_unconfirmed',
                       'main_moved', 'release_mismatch', 'invalid_hosts', 'deploy_refused'):
            self.save(status='refused', reason=reason)
            self.assertEqual(self.sweep(), reason)
        self.save()
        for row in (dict(type='unknown_submitted'), dict(type='receipt', state='writer_unconfirmed'),
                    dict(type='receipt', status='needs_human'), dict(type='claim', status='write_ahead')):
            self.ledger.write_text(json.dumps(dict(row, node='writer-impl')))
            age(self.ledger)
            self.assertIn(self.sweep(), ('unknown_submitted', 'writer_unconfirmed', 'needs_human', 'prior_attempt_pending_claim'))
        settled = [dict(type='submit', node='worker-impl', node_type='implement', status='submitted', state='submitted',
                        attempt=1, fence=1, sample_ref='ctx-1', placement='local')]
        self.ledger.write_text(json.dumps(settled[0]))
        age(self.ledger)
        self.assertEqual(self.sweep(), 'resume')
        settled.append(dict(type='receipt', node='worker-impl', node_type='implement', status='completed', state='completed',
                            attempt=1, fence=1, sample_ref='ctx-1', exit_code=0))
        self.ledger.write_text(''.join(json.dumps(row) + '\n' for row in settled))
        age(self.ledger)
        self.assertEqual(self.sweep(), 'resume')
        self.ledger.write_text('{')
        age(self.ledger)
        self.assertEqual(self.sweep(), 'ledger_unreadable')
        self.ledger.unlink()
        for path, doc, reason in (('handoff.json', dict(intent=True), 'handoff_start_unknown'),
                                  ('split-workers/test/state.json', dict(status='starting'), 'split_start_unknown'),
                                  ('engine/cursor_claims/task/node-impl/in-flight.json', dict(attempt=1), 'prior_attempt_pending_claim')):
            file = self.directory / path
            file.parent.mkdir(parents=True, exist_ok=True)
            entry._write_json(file, doc)
            self.assertEqual(self.sweep(), reason)
            file.unlink()
        self.ship_record('dispatching')
        self.assertEqual(self.sweep(), 'dispatch_unconfirmed')
        self.assertEqual(json.loads(self.journal.read_text())['status'], 'running')
        self.assertEqual(self.launch.call_count, 2)
        self.send.assert_called_once()

    def test_journal_without_origin_file(self):
        self.assertFalse((self.directory / 'origin.json').exists())
        self.journal.write_text('{')
        age(self.journal)
        self.assertEqual(self.sweep(), 'unreadable_journal')
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.save(phase='ship')
        self.assertEqual(self.resume()[0], 0)
        self.assertIn('orca_session_id:starter', self.send.call_args.args[0])

    def test_unreadable_journal_uses_original_destination_once(self):
        entry._write_json(self.directory / 'origin.json', dict(repo=REPO, origin='starter', auto_resume=True))
        self.journal.write_text('{')
        age(self.journal)
        for _ in range(2):
            self.assertEqual(self.sweep(), 'unreadable_journal')
        self.launch.assert_not_called()
        self.send.assert_called_once()
        self.assertIn('orca_session_id:starter', self.send.call_args.args[0])
        self.assertEqual(self.journal.read_text(), '{')

    def test_registry_failure_does_not_stop_start(self):
        host_reservations.registry_path().write_text('{')
        self.assertEqual(self.start_run(), '')
        self.assertEqual(self.command('go', '--sweep', '--repo', REPO)[0], 1)
