"""Isolated unit and CLI integration tests for Mac service, LaunchAgent, lock, uninstall, and doctor."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

from client.collector import CollectionError, Collector
from client.mac_service import (
    InstanceLock,
    LockContentionError,
    build_launch_agent_plist,
    inspect_lock,
    install_service,
    run_doctor,
    run_resident_loop,
    service_status,
    set_autostart,
    start_service,
    stop_service,
    uninstall_service,
)
from client.upload import Uploader, private_write
from w2f_protocol.ingest import VERSION as PROTOCOL_VERSION, digest

ROOT = Path(__file__).resolve().parents[1]

FAKE_READER = '''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args and args[0] == 'doctor':
    sys.stdout.write(json.dumps({'ok': True, 'checks': [{'name': 'db', 'secret': os.environ.get('CANARY_READER_SECRET', '')}]}))
    sys.stderr.write('reader stderr secret: ' + os.environ.get('CANARY_READER_SECRET', ''))
    sys.exit(0)

def arg(name, default=None):
    return args[args.index(name) + 1] if name in args else default

rows = json.loads(Path(os.environ['CLIENT_TEST_SOURCE']).read_text(encoding='utf-8'))
base = int(arg('--after-local-id', '0'))
high = int(arg('--through-local-id', str(max([r['local_id'] for r in rows], default=0))))
after = int(arg('--page-after-local-id', str(base)))
limit = int(arg('--limit', '100'))
rows = [r for r in rows if base < r['local_id'] <= high and r['local_id'] > after]
page = rows[:limit]
print(json.dumps({
    'ok': True,
    'data': {
        'contract': 'ordered_sync_v1',
        'messages': page,
        'through_local_id': high,
        'has_more': len(rows) > limit,
        'next': {'time': page[-1]['create_time'], 'local_id': page[-1]['local_id']} if len(rows) > limit else None,
    },
}))
'''


def make_fake_reader(directory: Path) -> Path:
    reader = directory / 'fake-rion-wechat-cli'
    reader.write_text(f'#!{sys.executable}\n' + FAKE_READER, encoding='utf-8')
    reader.chmod(0o700)
    return reader


def write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    private_write(path, json.dumps(payload, ensure_ascii=False).encode('utf-8'))


class FakeLaunchctl:
    def __init__(self, *, print_rc=113, print_stdout='', disable_rc=0, bootout_rc=0):
        self.calls = []
        self.print_rc = print_rc
        self.print_stdout = print_stdout
        self.disable_rc = disable_rc
        self.bootout_rc = bootout_rc
        self.bootstrapped = False

    def __call__(self, argv):
        self.calls.append(list(argv))
        sub = argv[1] if len(argv) > 1 else ''
        if sub == 'print':
            if self.bootstrapped and self.print_rc != 0:
                return subprocess.CompletedProcess(argv, 0, stdout='state = running\npid = 5150\nlast exit code = 0\n', stderr='')
            return subprocess.CompletedProcess(argv, self.print_rc, stdout=self.print_stdout, stderr='' if self.print_rc == 0 else 'Could not find service')
        if sub == 'bootstrap':
            self.bootstrapped = True
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        if sub == 'bootout':
            self.bootstrapped = False
            stderr = '' if self.bootout_rc == 0 else 'Could not find service'
            return subprocess.CompletedProcess(argv, self.bootout_rc, stdout='', stderr=stderr)
        if sub == 'disable':
            return subprocess.CompletedProcess(argv, self.disable_rc, stdout='', stderr='')
        return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')


@unittest.skipIf(sys.platform == 'win32', 'Mac service tests require POSIX locks and process semantics')
class MacServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='w2f-mac-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state_dir = self.root / 'profile-a' / 'state'
        self.service_dir = self.root / 'profile-a' / 'state-service'
        self.plist_dir = self.root / 'LaunchAgents'
        self.source = self.root / 'source.json'
        self.source.write_text('[]', encoding='utf-8')
        self.reader = make_fake_reader(self.root)
        self.env = {
            **os.environ,
            'CLIENT_TEST_SOURCE': str(self.source),
        }

    def run_cli(self, *args, check=False):
        return subprocess.run(
            [sys.executable, '-m', 'client', '--state-dir', str(self.state_dir), *args],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
            check=check,
        )

    def write_source_rows(self, count, text_prefix='测试消息'):
        rows = [
            {
                'talker': 'synthetic-room',
                'local_id': i,
                'server_id': str(100 + i),
                'sender_wxid': 'synthetic-sender',
                'sender': '测试者',
                'create_time': 1000 + i,
                'local_type': 1,
                'kind_name': 'text',
                'text': f'{text_prefix} {i}',
            }
            for i in range(1, count + 1)
        ]
        self.source.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        return rows

    def init_client(self):
        res = self.run_cli('init', '--reader', str(self.reader), '--account', 'synthetic-account')
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return json.loads(res.stdout)


class SingleInstanceLockTests(MacServiceTestBase):
    def test_in_process_contention_and_clean_release(self):
        first = InstanceLock(self.state_dir, profile='teamA', service_dir=self.service_dir)
        first.acquire()
        self.addCleanup(first.release)

        inspected = inspect_lock(self.state_dir, self.service_dir)
        self.assertTrue(inspected['locked'])
        self.assertFalse(inspected['stale'])
        self.assertEqual(inspected['pid'], os.getpid())

        second = InstanceLock(self.state_dir, profile='teamA', service_dir=self.service_dir)
        with self.assertRaises(LockContentionError) as caught:
            second.acquire()
        self.assertEqual(caught.exception.code, 'already_running')
        self.assertEqual(caught.exception.pid, os.getpid())
        self.assertIn('mac status', str(caught.exception))

        first.release()
        after = inspect_lock(self.state_dir, self.service_dir)
        self.assertFalse(after['locked'])
        self.assertFalse(after['stale'])
        self.assertIsNone(after['pid'])
        self.assertIsNone(after['stale_pid'])

    def test_stale_lock_inspection_and_recovery(self):
        self.service_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_file = self.service_dir / 'collector.lock'
        lock_file.write_text(json.dumps({'pid': 999999, 'started_at': 123.0}), encoding='utf-8')

        inspected = inspect_lock(self.state_dir, self.service_dir)
        self.assertFalse(inspected['locked'])
        self.assertTrue(inspected['stale'])
        self.assertEqual(inspected['stale_pid'], 999999)
        # Inspection must not mutate stale lockfile before acquisition.
        self.assertEqual(json.loads(lock_file.read_text(encoding='utf-8'))['pid'], 999999)

        lock = InstanceLock(self.state_dir, service_dir=self.service_dir).acquire()
        try:
            self.assertTrue(lock.stale_recovered)
            self.assertEqual(lock.recovered_stale_pid, 999999)
            self.assertEqual(json.loads(lock_file.read_text(encoding='utf-8'))['pid'], os.getpid())
        finally:
            lock.release()


class LaunchAgentLifecycleTests(MacServiceTestBase):
    def test_install_preserves_venv_symlink_and_allows_subsequent_init(self):
        venv_bin = self.root / 'venv' / 'bin'
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / 'python3'
        venv_python.symlink_to(sys.executable)

        launchctl = FakeLaunchctl()
        installed = install_service(
            self.state_dir,
            profile='colleague-a',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            python_executable=str(venv_python),
            working_dir=ROOT,
            interval_seconds=7,
            max_backoff_seconds=120,
            run_at_load=True,
            defer_unsupported=True,
            launchctl_runner=launchctl,
        )
        self.assertTrue(installed['ok'])
        self.assertEqual(installed['label'], 'com.w2f.client.colleague-a')
        # state_dir must NOT exist yet so Collector.initialize() succeeds afterwards.
        self.assertFalse(self.state_dir.exists())

        plist_path = Path(installed['plist_path'])
        self.assertTrue(plist_path.is_file())
        parsed = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(parsed['Label'], 'com.w2f.client.colleague-a')
        self.assertEqual(parsed['ProgramArguments'][0], str(venv_python))
        self.assertTrue(parsed['RunAtLoad'])
        self.assertEqual(parsed['KeepAlive'], {'SuccessfulExit': False})
        self.assertEqual(parsed['ThrottleInterval'], 30)
        self.assertEqual(parsed['ProcessType'], 'Background')
        self.assertIn('--defer-unsupported', parsed['ProgramArguments'])
        self.assertTrue(parsed['StandardOutPath'].endswith('/logs/stdout.log'))
        self.assertTrue(parsed['StandardErrorPath'].endswith('/logs/stderr.log'))
        self.assertNotIn('token', json.dumps(parsed).lower())

        # Subsequent client init succeeds cleanly.
        status = self.init_client()
        self.assertEqual(status['source_account'], 'synthetic-account')

    def test_start_stop_autostart_status_and_dry_run(self):
        launchctl = FakeLaunchctl()
        dry_install = install_service(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            python_executable=sys.executable,
            working_dir=ROOT,
            dry_run=True,
        )
        self.assertTrue(dry_install['dry_run'])
        self.assertFalse((self.plist_dir / 'com.w2f.client.p1.plist').exists())
        self.assertFalse(self.service_dir.exists())

        install_service(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            python_executable=sys.executable,
            working_dir=ROOT,
        )

        # Dry-run start/stop/autostart execute zero launchctl commands.
        dry_start = start_service(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            dry_run=True,
            launchctl_runner=launchctl,
            uid=501,
        )
        self.assertTrue(dry_start['dry_run'])
        self.assertEqual(launchctl.calls, [])
        self.assertEqual([c[1] for c in dry_start['commands']], ['enable', 'print', 'bootstrap', 'kickstart'])

        # Real start runs enable -> print -> bootstrap -> kickstart.
        started = start_service(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            launchctl_runner=launchctl,
            uid=501,
        )
        self.assertFalse(started['already_running'])
        self.assertEqual([c[1] for c in launchctl.calls], ['enable', 'print', 'bootstrap', 'kickstart'])

        # Duplicate start while lock is held returns already_running without launchctl calls.
        launchctl.calls.clear()
        lock = InstanceLock(self.state_dir, profile='p1', service_dir=self.service_dir).acquire()
        try:
            dup = start_service(
                self.state_dir,
                profile='p1',
                service_dir=self.service_dir,
                plist_dir=self.plist_dir,
                launchctl_runner=launchctl,
                uid=501,
            )
            self.assertTrue(dup['already_running'])
            self.assertEqual(dup['pid'], os.getpid())
            self.assertEqual(launchctl.calls, [])
        finally:
            lock.release()

        # Autostart toggle updates RunAtLoad without changing user_stopped.
        set_autostart(self.state_dir, enabled=False, profile='p1', service_dir=self.service_dir, plist_dir=self.plist_dir)
        plist_data = plistlib.loads((self.plist_dir / 'com.w2f.client.p1.plist').read_bytes())
        self.assertFalse(plist_data['RunAtLoad'])

        st_running = service_status(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            launchctl_runner=launchctl,
            uid=501,
        )
        self.assertTrue(st_running['plist_installed'])
        self.assertFalse(st_running['autostart_enabled'])
        self.assertFalse(st_running['user_stopped'])
        self.assertTrue(st_running['launchd']['running'])
        self.assertEqual(st_running['launchd']['pid'], 5150)

        # Stop disables and boots out LaunchAgent, persists user_stopped=True across restarts.
        launchctl.calls.clear()
        killed = []
        stopped = stop_service(
            self.state_dir,
            profile='p1',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            launchctl_runner=launchctl,
            kill_fn=lambda pid, sig: killed.append((pid, sig)),
            uid=501,
        )
        self.assertTrue(stopped['user_stopped'])
        self.assertTrue(stopped['booted_out'])
        self.assertEqual([c[1] for c in launchctl.calls], ['disable', 'bootout'])

        # Even on subsequent run_resident_loop (e.g. Mac reboot/re-login), user_stopped keeps service off.
        self.init_client()
        write_private_json(self.state_dir / 'cloud.json', {'url': 'https://cloud.example', 'ca': 'ca.pem', 'credentials': {'token': 'x' * 32}})
        skipped = run_resident_loop(self.state_dir, profile='p1', service_dir=self.service_dir, max_cycles=1)
        self.assertEqual(skipped['status'], 'skipped_user_stopped')
        self.assertEqual(skipped['cycles_completed'], 0)

    def test_stop_signals_foreign_lock_holder_and_uninstall_preserves_all_local_data(self):
        self.init_client()
        self.write_source_rows(2)
        self.assertEqual(self.run_cli('enable', '--talker', 'synthetic-room').returncode, 0)
        self.write_source_rows(4)
        self.assertEqual(self.run_cli('collect').returncode, 0)
        collector = Collector(self.state_dir)
        pending_before = collector.pending()['events']
        self.assertEqual(len(pending_before), 2)

        # Spawn a real local-only subprocess holding the lock, then verify stop_service SIGTERMs it.
        proc = subprocess.Popen(
            [
                sys.executable, '-m', 'client', '--state-dir', str(self.state_dir),
                'mac', 'run', '--profile', 'safe', '--service-dir', str(self.service_dir),
                '--local-only', '--interval', '0.2',
            ],
            cwd=ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
        )
        try:
            deadline = time.time() + 10.0
            while time.time() < deadline:
                if inspect_lock(self.state_dir, self.service_dir)['locked']:
                    break
                time.sleep(0.05)
            else:
                self.fail('Timed out waiting for child lock')
            stop_live = stop_service(
                self.state_dir,
                profile='safe',
                service_dir=self.service_dir,
                plist_dir=self.plist_dir,
                launchctl_runner=FakeLaunchctl(bootout_rc=0),
                wait_seconds=5.0,
            )
            self.assertEqual(stop_live['signaled_pid'], proc.pid)
            self.assertFalse(stop_live['still_locked'])
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, out + err)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)

        # Acknowledge first event so we also verify retained recovery copies survive uninstall.
        first_event = pending_before[0]
        receipt = {
            'protocol': PROTOCOL_VERSION,
            'generation': str(uuid.uuid4()),
            'receipts': [{
                'event_id': first_event['event_id'],
                'payload_hash': digest(first_event),
                'binding_id': str(uuid.uuid4()),
                'state': 'stored',
            }],
        }
        Uploader(collector, clock=lambda: 100.0).record_receipt([first_event], receipt)
        write_private_json(
            self.state_dir / 'cloud.json',
            {'url': 'https://cloud.example', 'ca': 'cloud-ca.pem', 'credentials': {'token': 't' * 36, 'auth_version': 1}},
        )
        write_private_json(self.state_dir / 'enrollment-result.json', {'enrolled': True})

        wrapper = self.root / 'bin' / 'run-client.sh'
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text('#!/bin/sh\necho hi\n', encoding='utf-8')
        wrapper.chmod(0o700)

        launchctl = FakeLaunchctl(bootout_rc=3)
        install_service(
            self.state_dir,
            profile='safe',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            python_executable=sys.executable,
            working_dir=ROOT,
            wrapper_path=wrapper,
        )
        plist_path = self.plist_dir / 'com.w2f.client.safe.plist'

        # Reject unsafe wrapper inside state_dir.
        unsafe = self.state_dir / 'collector.sqlite3'
        with self.assertRaises(CollectionError) as caught:
            uninstall_service(
                self.state_dir,
                profile='safe',
                service_dir=self.service_dir,
                plist_dir=self.plist_dir,
                wrapper_path=unsafe,
                launchctl_runner=launchctl,
            )
        self.assertEqual(caught.exception.code, 'unsafe_uninstall_path')
        self.assertTrue(plist_path.exists())

        # Dry-run uninstall removes nothing.
        dry = uninstall_service(
            self.state_dir,
            profile='safe',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            dry_run=True,
            launchctl_runner=launchctl,
        )
        self.assertTrue(dry['dry_run'])
        self.assertTrue(plist_path.exists())
        self.assertTrue(wrapper.exists())

        # Real uninstall removes ONLY plist & external wrapper, preserving SQLite, cloud.json, logs.
        removed = uninstall_service(
            self.state_dir,
            profile='safe',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            launchctl_runner=launchctl,
        )
        self.assertTrue(removed['ok'])
        self.assertFalse(plist_path.exists())
        self.assertFalse(wrapper.exists())
        self.assertIn(str(plist_path), removed['removed_paths'])
        self.assertIn(str(wrapper), removed['removed_paths'])
        self.assertIn(str(self.state_dir), removed['preserved_paths'])
        self.assertIn(str(self.state_dir / 'collector.sqlite3'), removed['preserved_paths'])
        self.assertIn(str(self.state_dir / 'cloud.json'), removed['preserved_paths'])
        self.assertIn(str(self.service_dir / 'logs'), removed['preserved_paths'])
        self.assertIn('管理员', removed['cloud_authorization_note'])

        # All pending & retained records in SQLite remain intact.
        after = Collector(self.state_dir)
        self.assertEqual(len(after.pending()['events']), 1)
        self.assertEqual(after.status()['retained_count'], 1)
        self.assertTrue((self.state_dir / 'cloud.json').exists())
        self.assertTrue((self.state_dir / 'enrollment-result.json').exists())
        self.assertTrue((self.service_dir / 'logs' / 'service.jsonl').exists())


class ResidentLoopAndSignalTests(MacServiceTestBase):
    def test_requires_enrollment_unless_local_only(self):
        self.init_client()
        res = run_resident_loop(self.state_dir, service_dir=self.service_dir, max_cycles=1)
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'not_enrolled')
        self.assertEqual(res['exit_code'], 1)

    def test_sigterm_as_soon_as_lock_pid_is_visible(self):
        self.init_client()
        # Signal the fixture itself at the first observable lock boundary, before
        # acquire() returns to the resident loop. Never signal the test runner.
        program = """
import os, runpy, signal
from client.mac_service import InstanceLock, _update_service_state
acquire = InstanceLock.acquire
def stop_immediately(lock):
    acquire(lock)
    _update_service_state(lock.service_dir, user_stopped=True)
    os.kill(os.getpid(), signal.SIGTERM)
    return lock
InstanceLock.acquire = stop_immediately
runpy.run_module('client', run_name='__main__', alter_sys=True)
"""
        proc = subprocess.run(
            [sys.executable, '-c', program, '--state-dir', str(self.state_dir),
             'mac', 'run', '--service-dir', str(self.service_dir), '--local-only', '--max-cycles', '1'],
            cwd=ROOT, env=self.env, capture_output=True, text=True, encoding='utf-8', timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result['signal'], 'SIGTERM')
        self.assertEqual(result['cycles_completed'], 0)
        state = json.loads((self.service_dir / 'service-state.json').read_text(encoding='utf-8'))
        self.assertTrue(state['user_stopped'])
        self.assertFalse(inspect_lock(self.state_dir, self.service_dir)['locked'])

    def test_subprocess_collect_contention_and_graceful_sigterm(self):
        self.write_source_rows(1)
        self.init_client()
        self.run_cli('enable', '--talker', 'synthetic-room')
        self.write_source_rows(4)

        proc = subprocess.Popen(
            [
                sys.executable, '-m', 'client', '--state-dir', str(self.state_dir),
                'mac', 'run', '--service-dir', str(self.service_dir),
                '--local-only', '--interval', '0.1',
            ],
            cwd=ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
        )
        try:
            deadline = time.time() + 10.0
            while time.time() < deadline:
                lock = inspect_lock(self.state_dir, self.service_dir)
                db = Collector(self.state_dir)
                if lock['locked'] and db.status()['pending_count'] == 3:
                    break
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f'Resident process exited early: rc={proc.returncode} out={out} err={err}')
                time.sleep(0.05)
            else:
                self.fail('Timed out waiting for resident subprocess to lock and collect')

            # Second concurrent run must fail immediately with exit code 2 and running PID.
            second = self.run_cli('mac', 'run', '--service-dir', str(self.service_dir), '--local-only')
            self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
            second_json = json.loads(second.stdout)
            self.assertEqual(second_json['error_code'], 'already_running')
            self.assertEqual(second_json['pid'], proc.pid)

            # Graceful SIGTERM exits 0, releases lock, leaves SQLite consistent.
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stdout + stderr)
            summary = json.loads(stdout)
            self.assertTrue(summary['ok'])
            self.assertEqual(summary['status'], 'stopped_by_signal')
            self.assertEqual(summary['signal'], 'SIGTERM')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        lock_after = inspect_lock(self.state_dir, self.service_dir)
        self.assertFalse(lock_after['locked'])
        self.assertFalse(lock_after['stale'])

        with closing(sqlite3.connect(self.state_dir / 'collector.sqlite3')) as conn:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(Collector(self.state_dir).status()['pending_count'], 3)

    def test_attention_error_stops_cleanly_and_retryable_uses_backoff(self):
        self.init_client()
        write_private_json(
            self.state_dir / 'cloud.json',
            {'url': 'https://cloud.example', 'ca': 'ca.pem', 'credentials': {'token': 'z' * 36}},
        )

        sleeps = []

        class RetryThenRecoverCollector:
            def __init__(self, state_dir):
                self.path = Path(state_dir) / 'collector.sqlite3'
                self.calls = 0

            def collect(self, defer_unsupported=False):
                self.calls += 1
                if self.calls <= 2:
                    raise CollectionError('reader_unavailable', 'transient')
                return {'streams': []}

        class FakeUploader:
            def __init__(self, collector, clock=time.time):
                self.prune_calls = 0

            def upload(self):
                return {'errors': []}

            def prune(self):
                self.prune_calls += 1
                return {'deleted_count': 0}

        res = run_resident_loop(
            self.state_dir,
            service_dir=self.service_dir,
            interval_seconds=1.0,
            max_backoff_seconds=3.0,
            max_cycles=3,
            collector_factory=RetryThenRecoverCollector,
            uploader_factory=FakeUploader,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res['cycles_completed'], 3)
        self.assertEqual(res['consecutive_errors'], 0)
        # Error 1 -> backoff 2.0; Error 2 -> capped at 3.0.
        self.assertEqual(sleeps, [2.0, 3.0])

        # Hard auth revocation exits cleanly with exit_code=0 so launchd does not crash-loop.
        class RevokedUploader:
            def __init__(self, collector, clock=time.time):
                pass

            def upload(self):
                raise CollectionError('authorization_revoked', 'revoked')

        class OkCollector:
            def __init__(self, state_dir):
                self.path = Path(state_dir) / 'collector.sqlite3'

            def collect(self, defer_unsupported=False):
                return {'streams': []}

        revoked = run_resident_loop(
            self.state_dir,
            service_dir=self.service_dir,
            max_cycles=5,
            collector_factory=OkCollector,
            uploader_factory=RevokedUploader,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(revoked['exit_code'], 0)
        self.assertEqual(revoked['status'], 'attention_required')
        self.assertEqual(revoked['attention_required'], 'authorization_revoked')
        self.assertEqual(revoked['cycles_completed'], 1)

    def test_stop_event_during_collect_skips_upload_and_cli_state_dir_positions(self):
        self.init_client()
        write_private_json(
            self.state_dir / 'cloud.json',
            {'url': 'https://cloud.example', 'ca': 'ca.pem', 'credentials': {'token': 'q' * 36}},
        )
        stop_event = threading.Event()
        upload_called = []

        class SignalingCollector:
            def __init__(self, state_dir):
                self.path = Path(state_dir) / 'collector.sqlite3'

            def collect(self, defer_unsupported=False):
                stop_event.set()
                return {'streams': []}

        class GuardUploader:
            def __init__(self, collector, clock=time.time):
                pass

            def upload(self):
                upload_called.append(True)
                return {'errors': []}

            def prune(self):
                return {'deleted_count': 0}

        res = run_resident_loop(
            self.state_dir,
            service_dir=self.service_dir,
            max_cycles=5,
            stop_event=stop_event,
            collector_factory=SignalingCollector,
            uploader_factory=GuardUploader,
            install_signal_handlers=False,
        )
        self.assertEqual(res['exit_code'], 0)
        self.assertEqual(res['status'], 'stopped')
        self.assertEqual(upload_called, [])

        # Verify `python -m client mac <cmd> --state-dir ...` works alongside `--state-dir ... mac <cmd>`
        alt = subprocess.run(
            [
                sys.executable, '-m', 'client', 'mac', 'install',
                '--state-dir', str(self.state_dir),
                '--service-dir', str(self.service_dir),
                '--plist-dir', str(self.plist_dir),
                '--profile', 'altcli',
                '--dry-run',
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(alt.returncode, 0, alt.stdout + alt.stderr)
        self.assertEqual(json.loads(alt.stdout)['label'], 'com.w2f.client.altcli')

        # Reject symlinked state_dir cleanly.
        symlink_state = self.root / 'link-state'
        symlink_state.symlink_to(self.state_dir)
        bad = subprocess.run(
            [sys.executable, '-m', 'client', 'mac', 'status', '--state-dir', str(symlink_state), '--plist-dir', str(self.plist_dir)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(json.loads(bad.stdout)['error']['code'], 'state_path')


class DoctorAndInstallerTests(MacServiceTestBase):
    def test_doctor_json_human_and_strict_secret_redaction(self):
        canary_token = 'tok_' + ('CanaryBearer' * 3)
        canary_code = 'code_' + ('CanaryEnroll' * 3)
        canary_chat = 'CANARY_PRIVATE_CHAT_TEXT_' + 'ABC123'
        canary_reader = 'CANARY_READER_SECRET_' + 'XYZ789'

        self.write_source_rows(1)
        self.init_client()
        self.run_cli('enable', '--talker', 'synthetic-room')
        self.write_source_rows(2, text_prefix=canary_chat)
        self.run_cli('collect')

        ca_file = self.state_dir / 'cloud-ca-test.pem'
        ca_file.write_text('-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n', encoding='utf-8')
        write_private_json(
            self.state_dir / 'cloud.json',
            {
                'url': 'https://cloud.example:8443',
                'ca': ca_file.name,
                'credentials': {
                    'protocol': PROTOCOL_VERSION,
                    'device_id': 'dev-1',
                    'source_account': 'synthetic-account',
                    'auth_version': 1,
                    'token': canary_token,
                },
            },
        )
        write_private_json(self.state_dir / 'enrollment-result.json', {'enrolled': True})
        write_private_json(
            self.state_dir / 'enrollment-pending.json',
            {'request': {'code': canary_code, 'token': canary_token}},
        )

        install_service(
            self.state_dir,
            profile='doc',
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            python_executable=sys.executable,
            working_dir=ROOT,
        )

        self.env['CANARY_READER_SECRET'] = canary_reader
        doc_json_res = self.run_cli(
            'mac', 'doctor',
            '--profile', 'doc',
            '--service-dir', str(self.service_dir),
            '--plist-dir', str(self.plist_dir),
            '--reader', str(self.reader),
            '--live-reader-probe',
            '--json',
        )
        self.assertEqual(doc_json_res.returncode, 0, doc_json_res.stdout + doc_json_res.stderr)
        report = json.loads(doc_json_res.stdout)
        self.assertTrue(report['ok'])
        for key in ('python', 'platform', 'reader', 'state_dir', 'database', 'enrollment', 'launch_agent', 'instance_lock', 'cloud_https'):
            self.assertIn(key, report['checks'])
        self.assertTrue(report['checks']['reader']['probe_ok'])
        self.assertEqual(report['checks']['reader']['probe_check_count'], 1)
        self.assertTrue(report['checks']['enrollment']['token_present'])
        self.assertEqual(report['checks']['enrollment']['cloud_host'], 'cloud.example:8443')
        self.assertTrue(report['human_summary'])

        doc_human_res = self.run_cli(
            'mac', 'doctor',
            '--profile', 'doc',
            '--service-dir', str(self.service_dir),
            '--plist-dir', str(self.plist_dir),
            '--reader', str(self.reader),
            '--live-reader-probe',
        )
        self.assertEqual(doc_human_res.returncode, 0)
        self.assertIn('[PASS] reader:', doc_human_res.stdout)

        status_res = self.run_cli(
            'mac', 'status',
            '--profile', 'doc',
            '--service-dir', str(self.service_dir),
            '--plist-dir', str(self.plist_dir),
            '--json',
        )
        self.assertEqual(status_res.returncode, 0)

        log_text = (self.service_dir / 'logs' / 'service.jsonl').read_text(encoding='utf-8')
        combined_outputs = '\n'.join([doc_json_res.stdout, doc_human_res.stdout, status_res.stdout, log_text])
        for secret in (canary_token, canary_code, canary_chat, canary_reader):
            self.assertNotIn(secret, combined_outputs)

    def test_doctor_cloud_https_probe_with_mocked_opener(self):
        self.init_client()
        ca_file = self.state_dir / 'cloud-ca-test.pem'
        ca_file.write_text('-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n', encoding='utf-8')
        canary_token = 'tok_' + ('CloudCheck' * 4)
        write_private_json(
            self.state_dir / 'cloud.json',
            {
                'url': 'https://cloud.example:8443',
                'ca': ca_file.name,
                'credentials': {'token': canary_token, 'auth_version': 1},
            },
        )

        seen_headers = []

        class FakeResp:
            def __init__(self, status=200, body=b'{"status":"ok"}'):
                self.status = status
                self._body = body

            def read(self, _n=-1):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeOpener:
            def open(self, req, timeout=10):
                seen_headers.append(dict(req.header_items()))
                return FakeResp(200)

        report = run_doctor(
            self.state_dir,
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            reader=self.reader,
            check_cloud=True,
            https_opener=lambda _ca: FakeOpener(),
            launchctl_runner=FakeLaunchctl(),
        )
        cloud = report['checks']['cloud_https']
        self.assertEqual(cloud['status'], 'pass')
        self.assertTrue(cloud['tls_verified'])
        self.assertTrue(cloud['reachable'])
        self.assertTrue(cloud['session_authorized'])
        self.assertNotIn(canary_token, json.dumps(report))
        self.assertTrue(any(h.get('Authorization') == 'Bearer ' + canary_token for h in seen_headers))

        bad = run_doctor(
            self.state_dir,
            service_dir=self.service_dir,
            plist_dir=self.plist_dir,
            reader=self.reader,
            check_cloud=True,
            cloud_url='http://insecure.example',
            ca_file=ca_file,
            launchctl_runner=FakeLaunchctl(),
        )
        self.assertEqual(bad['checks']['cloud_https']['status'], 'fail')
        self.assertFalse(bad['ok'])

    def test_install_mac_client_sh_syntax_and_dry_run_smoke(self):
        # Run only fixed fixture scripts. The QA guard must still reject a general shell.
        source = (ROOT / 'scripts' / 'install_mac_client.sh').read_bytes()
        scripts = self.root / 'scripts'
        scripts.mkdir()
        lint = scripts / 'syntax.sh'
        lint.write_bytes(b'#!/bin/bash -n\n' + source)
        lint.chmod(0o700)
        syntax = subprocess.run([str(lint)], capture_output=True, text=True, timeout=15)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        installer = scripts / 'install_mac_client.sh'
        installer.write_bytes(source)
        installer.chmod(0o700)
        smoke_state = self.root / 'smoke' / 'state'
        smoke_venv = self.root / 'smoke' / 'venv'
        smoke_plist = self.root / 'smoke' / 'LaunchAgents'
        res = subprocess.run(
            [
                str(installer),
                '--dry-run',
                '--profile', 'smoke',
                '--state-dir', str(smoke_state),
                '--venv-dir', str(smoke_venv),
                '--plist-dir', str(smoke_plist),
                '--python', sys.executable,
                '--reader', str(self.reader),
            ],
            cwd=ROOT,
            env={**self.env, 'PYTHONPATH': os.pathsep.join(filter(None, [self.env.get('PYTHONPATH'), str(ROOT)]))},
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn('com.w2f.client.smoke', res.stdout)
        self.assertIn('[dry-run]', res.stdout)
        self.assertFalse(smoke_state.exists())
        self.assertFalse(smoke_venv.exists())
        self.assertFalse(smoke_plist.exists())


if __name__ == '__main__':
    unittest.main()
