"""One isolated test process. Public evidence contains no raw test output."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import time
import socket
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# An explicit supported-platform contract, never a blanket waiver for skips.
PLATFORM_EXCLUSIONS = {
    # fclonefileat and APFS are macOS-specific. The independent protocol and
    # pagination tests in test_poll_io still run on the Windows and Linux jobs.
    'test_m3_io.Darwin.test_doctor_m14': {'win32', 'linux'},
    'test_m3_io.Darwin.test_vnode_silence_write_rebind': {'win32', 'linux'},
    'test_readerd.Darwin.test_m2_media_batch_reuse_and_invalidation': {'win32', 'linux'},
    'test_readerd.Darwin.test_m2_media_idle_expiry_and_timeout': {'win32', 'linux'},
    'test_readerd.Darwin.test_m2_mac_service_collector_relay_mirror_uds': {'win32', 'linux'},
    'test_readerd.Darwin.test_cursor_chronological_p0_parity': {'win32', 'linux'},
    'test_readerd.Darwin.test_watch_pressure_enter_backoff': {'win32', 'linux'},
    'test_readerd.Darwin.test_watch_pressure_backoff': {'win32', 'linux'},
    'test_readerd.Darwin.test_watch_pressure_large': {'win32', 'linux'},
    'test_readerd.Darwin.test_watch_pressure_combined': {'win32', 'linux'},
    'test_readerd.Darwin.test_shared_snapshot_p0_parity_cache_and_metadata': {'win32', 'linux'},
    'test_readerd.Darwin.test_uncovered_and_schema_reprobe_cold_anchor': {'win32', 'linux'},
    'test_readerd.Darwin.test_rotation_redaction_and_fenced_read': {'win32', 'linux'},
    'test_readerd.Darwin.test_multipage_lease_and_watch_probe': {'win32', 'linux'},
    'test_readerd.Darwin.test_rebind_and_event_during_probe': {'win32', 'linux'},
    'test_readerd.Darwin.test_clamp_and_collision': {'win32', 'linux'},
    'test_readerd.Darwin.test_timeout_and_exception_cleanup': {'win32', 'linux'},
    'test_readerd.Darwin.test_singleton_and_auth': {'win32', 'linux'},
    'test_readerd.Darwin.test_rpc_and_real_kqueue': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_doctor': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_sqlcipher_no_checkpoint_or_shm': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_absent_empty_partial_and_retry_exhaustion': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_replacement_truncate_and_wal_appearance_freeze_snapshot': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_concurrent_checkpoints': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_mutations_must_be_detected': {'win32', 'linux'},
    'test_snapshot_io.Snapshots.test_cross_volume_budget_rate_limit_recovery_and_append': {'win32', 'linux'},
    'test_poll_io.Fixture.test_resident_no_write_transactions_or_idle_state_flushes': {'win32', 'linux'},
    'test_poll_io.Fixture.test_worker_liveness_without_heartbeats': {'win32'},
    # Keep Mac service skips explicit. New tests require separate platform review.
    'test_mac_client_service.SingleInstanceLockTests.test_in_process_contention_and_clean_release': {'win32'},
    'test_mac_client_service.SingleInstanceLockTests.test_stale_lock_inspection_and_recovery': {'win32'},
    'test_mac_client_service.LaunchAgentLifecycleTests.test_install_preserves_venv_symlink_and_allows_subsequent_init': {'win32'},
    'test_mac_client_service.LaunchAgentLifecycleTests.test_start_stop_autostart_status_and_dry_run': {'win32'},
    'test_mac_client_service.LaunchAgentLifecycleTests.test_stop_signals_foreign_lock_holder_and_uninstall_preserves_all_local_data': {'win32'},
    'test_mac_client_service.ResidentLoopAndSignalTests.test_requires_enrollment_unless_local_only': {'win32'},
    'test_mac_client_service.ResidentLoopAndSignalTests.test_sigterm_as_soon_as_lock_pid_is_visible': {'win32'},
    'test_mac_client_service.ResidentLoopAndSignalTests.test_subprocess_collect_contention_and_graceful_sigterm': {'win32'},
    'test_mac_client_service.ResidentLoopAndSignalTests.test_attention_error_stops_cleanly_and_retryable_uses_backoff': {'win32'},
    'test_mac_client_service.ResidentLoopAndSignalTests.test_stop_event_during_collect_skips_upload_and_cli_state_dir_positions': {'win32'},
    'test_mac_client_service.DoctorAndInstallerTests.test_doctor_json_human_and_strict_secret_redaction': {'win32'},
    'test_mac_client_service.DoctorAndInstallerTests.test_doctor_cloud_https_probe_with_mocked_opener': {'win32'},
    'test_mac_client_service.DoctorAndInstallerTests.test_install_mac_client_sh_syntax_and_dry_run_smoke': {'win32'},
    'test_realtime_wakeup.ReaderWakeupTest.test_rion_watch_wakes_worker_on_new_row': {'win32'},
    # ScheduledTasks autostart is a Windows-only product surface (agents/autostart.py
    # guards task_register/task_unregister with os.name checks); the commands
    # legitimately report not-applicable on POSIX runners.
    'test_autostart.TaskCommandTest.test_boot_command_uses_windowless_python_and_autostart': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_task_register_builds_logon_task': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_task_status_parses_query': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_task_unregister_failure_is_not_swallowed': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_task_unregister_is_idempotent': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_task_unregister_reports_leftover_task': {'linux', 'darwin'},
    'test_autostart.TaskCommandTest.test_unregister_and_status_scripts_surface_service_failure': {'linux', 'darwin'},
}


def restrict_network():
    """Catch accidental Python remote calls; not an OS/container security boundary."""
    original = socket.socket.connect
    original_ex = socket.socket.connect_ex

    def validate(address):
        if isinstance(address, tuple) and address[0] not in {'127.0.0.1', 'localhost', '::1'}:
            raise PermissionError('QA allows only loopback networking')

    def connect(sock, address):
        validate(address)
        return original(sock, address)

    def connect_ex(sock, address):
        validate(address)
        return original_ex(sock, address)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex


class EvidenceResult(unittest.TestResult):
    def __init__(self, progress_path=None):
        super().__init__()
        self.checks = []
        self.progress_path = progress_path
        self.test_started = None

    def write_progress(self, current=None):
        if self.progress_path is None:
            return
        identifier = current.id() if current is not None else None
        if identifier and not re.fullmatch(r'[A-Za-z0-9_.-]+', identifier):
            identifier = 'unidentified_test'
        value = {'completed': self.testsRun - (1 if current is not None else 0), 'current_test': identifier}
        temporary = self.progress_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(value), encoding='utf-8')
        temporary.replace(self.progress_path)

    def startTest(self, test):
        super().startTest(test)
        self.test_started = time.perf_counter()
        self.write_progress(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.write_progress()


    def record(self, test, status, err=None, reason=''):
        frames = []
        if err:
            for frame in traceback.extract_tb(err[2]):
                try:
                    relative = Path(frame.filename).resolve().relative_to(ROOT)
                except ValueError:
                    continue
                frames.append(f'{relative.as_posix()}:{frame.lineno} ({frame.name})')
        # Exception values can contain credentials or real paths. Only expose type
        # and repository-relative locations; never copy assertion text/locals.
        actual = ('Test passed' if status == 'passed' else
                  f'{err[0].__name__} in isolated regression test' if err else reason)
        record = {
            'id': f'unit.{test.id()}', 'title': f'Regression: {test.id()}',
            'status': status, 'expected': 'The regression test passes.',
            'actual': actual, 'evidence': frames[-4:],
            'related_issues': [], 'category': 'bug',
            'test_duration_seconds': round(time.perf_counter() - self.test_started, 3) if self.test_started is not None else None,
        }
        if err:
            # Preserve distinctions between assertion values without disclosing
            # those values. Normalize only the temporary fixture root.
            detail = str(err[1])
            root = os.environ.get('W2F_QA_ROOT')
            if root:
                detail = detail.replace(root, '<fixture-root>')
            record['failure_key'] = hashlib.sha256((err[0].__name__ + ':' + detail).encode()).hexdigest()
        self.checks.append(record)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, 'passed')

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record(test, 'failed', err)

    def addError(self, test, err):
        super().addError(test, err)
        self.record(test, 'blocked', err)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if sys.platform in PLATFORM_EXCLUSIONS.get(test.id(), set()):
            self.record(test, 'not_applicable', reason='This check does not apply to the current platform.')
        else:
            self.record(test, 'blocked', reason='Test skipped; platform or optional dependency needs review.')

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.record(test, 'blocked', reason='Known expected failure; not a passing check.')

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.record(test, 'blocked', reason='Unexpected success; update expected-failure declaration.')

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            # Do not publish arbitrary subtest parameter reprs.
            self.record(test, 'failed' if issubclass(err[0], AssertionError) else 'blocked', err)


def unit_checks(check=None, progress_path=None):
    loader = unittest.TestLoader()
    if check:
        sys.path.insert(0, str(ROOT / 'tests'))
        suite = loader.loadTestsFromName(check.removeprefix('unit.'))
    else:
        suite = loader.discover(str(ROOT / 'tests'))
    result = EvidenceResult(progress_path)
    suite.run(result)
    # A test with multiple subtest failures is one finding, never multiple issues.
    rows = {}
    for row in result.checks:
        prior = rows.get(row['id'])
        if prior:
            prior['evidence'] = sorted(set(prior['evidence'] + row['evidence']))
            if row.get('failure_key'):
                prior['failure_key'] = hashlib.sha256(
                    (prior.get('failure_key', '') + row['failure_key']).encode()
                ).hexdigest()
            if row['status'] == 'blocked':
                prior['status'] = 'blocked'
                prior['actual'] = row['actual']
        else:
            rows[row['id']] = row
    return list(rows.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--group', choices=('unit', 'probes', 'browser'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--check')
    args = parser.parse_args()
    restrict_network()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            if args.group == 'unit':
                rows = unit_checks(args.check, args.output.with_suffix('.progress.json'))
            elif args.group == 'probes':
                from qa.probes import run_checks
                rows = run_checks()
            else:
                from qa.browser_check import run_checks
                rows = run_checks()
        except Exception as exc:
            rows = [{'id': f'{args.group}.environment', 'title': f'{args.group} execution',
                     'status': 'blocked', 'expected': 'Test environment starts successfully.',
                     'actual': f'{type(exc).__name__}; inspect local environment.',
                     'evidence': [], 'related_issues': [], 'category': 'bug'}]
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
