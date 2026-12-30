"""Failure and redaction checks for the standalone comparison and gate runners."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
import sqlite3
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from integrations import shadow_compare as shadow
from scripts import shadow_compare as command
from scripts import p1_mutations, stress_snapshot_io, verify_p1_gates


def page(n, at, more=True):
    row = dict(talker='sample', sender='fake', sender_wxid='fake', server_id=str(n), text='body',
               kind_name='text', local_type=1, local_id=n, create_time=at)
    return dict(contract='ordered_sync_v1', through_local_id=12, messages=[row], has_more=more,
                next=dict(time=at, local_id=n))


class Shadow(unittest.TestCase):
    def scan(self, pages, other=None):
        left, right = Mock(side_effect=pages), Mock(side_effect=pages if other is None else other)
        delivered = []
        with ThreadPoolExecutor(2) as pool:
            high = shadow.paired_scan(pool, left, right, 'sample', 1, 1, delivered.extend)
        self.assertEqual(left.call_args_list, right.call_args_list)
        return high, delivered, left

    def test_nonmonotone(self):
        high, rows, reader = self.scan([page(11, 0), page(10, 1), dict(page(12, 1, False), next=None)])
        self.assertEqual(high, 12)
        self.assertEqual([r['local_id'] for r in rows], [11, 10, 12])
        self.assertEqual(reader.call_args.kwargs, dict(talker='sample', after_local_id=1, limit=1,
                         through_local_id=12, page_after_time=1, page_after_local_id=10))

    def test_parallel(self):
        ready = threading.Barrier(2, timeout=2)

        def read(**kw):
            ready.wait()
            return page(12, 1, False)

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(shadow.paired_scan(pool, read, read, 'sample', 1, 1, Mock()), 12)

    def test_malformed_even_if_both_readers_agree(self):
        for field, value in (('talker', 'another'), ('local_id', True), ('local_id', 13),
                             ('create_time', -1), ('server_id', []), ('text', None)):
            bad = page(12, 2, False)
            bad['messages'][0][field] = value
            with self.subTest(field=field), self.assertRaises(shadow.Difference):
                self.scan([bad])
        for bad in (page(11, 0), page(11, 2), page(10, 0), page(10, 2, False),
                    dict(page(12, 2), contract='wrong'), dict(page(12, 2), next=None),
                    dict(page(12, 2), next=dict(time=2, local_id=11)), dict(page(12, 2), has_more=1),
                    dict(page(12, 2), through_local_id=13), dict(page(12, 2), messages=[])):
            with self.subTest(), self.assertRaises(shadow.Difference):
                self.scan([page(11, 1), bad])

    def test_diff_redacts_untrusted_keys_and_values(self):
        a = page(12, 2, False)
        b = deepcopy(a)
        b['private-path'] = True
        b['messages'][0].update(text='secret', sender='private', private_name='private')
        with self.assertRaises(shadow.Difference) as caught:
            self.scan([a], [b])
        report = shadow.Report(False)
        report.errors.update(caught.exception.fields)
        summary = report.summary('difference')
        self.assertEqual(summary['differences'], 4)
        self.assertFalse(summary['comparison_ok'])
        for value in ('private', 'secret', 'body', 'sample-identity'):
            self.assertNotIn(value, json.dumps(summary))

    def test_explicit_rollback_beats_both_configured_and_default_routes(self):
        from integrations.readerd_client import native
        with patch.object(sys, 'platform', 'darwin'), patch.dict(os.environ, W2F_READERD_DISABLE='1'):
            for route in ('', 'unused'):
                os.environ['W2F_READERD_RUNTIME'] = route
                for reader in ('rion-wechat-cli', 'reader.sh', 'custom-cli'):
                    self.assertIsNone(native(reader))

    def test_p0_is_a_direct_cli_with_private_environment(self):
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env = command.environment(Path(tmp))
            if sys.platform != 'win32':
                self.assertEqual(Path(env['W2F_SNAPSHOT_DIR']).stat().st_mode & 0o777, 0o700)
        self.assertEqual(env['W2F_READERD_DISABLE'], '1')
        self.assertNotIn('RION_WECHAT_READER_CONFIG', env)
        result = dict(ok=True, data=page(12, 2, False))
        with patch.object(shadow.subprocess, 'run', return_value=Mock(
                returncode=0, stdout=json.dumps(result))) as launch:
            self.assertEqual(shadow.p0(['fixture'], env, talker='sample', after_local_id=1), result['data'])
        self.assertEqual(launch.call_args.args[0],
                         ['fixture', 'sync-page', '--talker', 'sample', '--after-local-id', '1'])
        self.assertEqual(launch.call_args.kwargs['stderr'], shadow.subprocess.DEVNULL)

    def test_no_p0_fallback(self):
        peer = shadow.Peer('unused', fallback=False)
        with patch.object(peer, 'connect', side_effect=OSError), patch.object(peer, '_p0') as cli:
            with self.assertRaises(OSError):
                peer.read(talker='sample')
            cli.assert_not_called()

    def test_estimates_and_empty_samples(self):
        report = shadow.Report(True)
        self.assertFalse(report.summary('complete')['comparison_ok'])
        self.assertEqual(report.summary('complete')['latency_source'], 'unavailable')
        report.times = [0.1]
        summary = report.summary('complete')
        self.assertIsNone(summary['measured_latency_ok'])
        self.assertEqual(summary['latency_source'], 'create_time_estimate')
        self.assertFalse(summary['comparison_ok'])
        self.assertIsNone(shadow.sustained([1, 2, 3]))
        self.assertTrue(shadow.sustained([1, 2, 3, 4, 5, 6]))
        self.assertFalse(shadow.sustained([1, 2, 3, 4, 5, 5]))

    def test_live_estimate_never_certifies_latency(self):
        report = shadow.Report(True)
        report.start -= 72 * 3600
        report.rounds = report.messages = 1
        report.stats = (1, 0, 0)
        report.peak = 1000
        report.hourly = [1000] * 72
        report.times = [5]
        self.assertIsNone(report.summary('complete')['measured_latency_ok'])
        self.assertFalse(report.summary('interrupted')['comparison_ok'])
        report.targets_without_samples = 1
        self.assertFalse(report.summary('complete')['comparison_ok'])

    def test_rss_bound_and_bad_stats(self):
        peer = Mock()
        peer.call.return_value = dict(snapshots=2, degraded=False)
        peer.process.memory_info.return_value.rss = 200000001
        report = shadow.Report(False)
        with self.assertRaises(MemoryError):
            report.sample(peer)
        peer.call.return_value = dict(snapshots='secret', degraded=False)
        with self.assertRaises(ValueError):
            report.sample(peer)
        self.assertNotIn('secret', json.dumps(report.summary('rss_limit')))

    def test_cli_errors_no_sensitive_output(self):
        for args, error, status in (([], RuntimeError('secret stderr'), 'reader_or_configuration_failure'),
                                    ([], KeyboardInterrupt(), 'interrupted'),
                                    (['--config', 'secret'], None, 'invalid_options'),
                                    (['--live'], None, 'invalid_options')):
            out = StringIO()
            with (patch.object(sys, 'argv', ['shadow', *args]), patch.object(sys, 'platform', 'darwin'),
                  patch.object(command.signal, 'signal'), patch.object(command, 'synthetic', side_effect=error),
                  patch.object(command, 'live') as live, redirect_stdout(out)):
                self.assertEqual(command.main(), 1)
                live.assert_not_called()
            self.assertNotIn('secret', out.getvalue())
            self.assertEqual(json.loads(out.getvalue())['status'], status)


class Gates(unittest.TestCase):
    def test_not_applicable(self):
        with patch.object(sys, 'platform', 'linux'):
            result = verify_p1_gates.run('quick', 2)
        self.assertFalse(result['synthetic_ok'])
        self.assertEqual(len(result['gates']), 6)
        self.assertTrue(all(g['ok'] is None for g in result['gates'].values()))

    def test_queue_preserves_duplicates(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE events(id,n); CREATE TABLE pending(id,n);'
                             'INSERT INTO events VALUES(1,-1),(2,-2);'
                             'INSERT INTO pending VALUES(1,-1),(1,-1);')
            stats = stress_snapshot_io.check_queue(db, db)
        self.assertEqual((stats['duplicates'], stats['missing'], stats['mismatches']), (1, 1, 1))

    def test_failures_cannot_kill_mutants(self):
        probes = {name: Mock() for name in p1_mutations.MUTATIONS}
        probes['salt'].side_effect = RuntimeError
        with (patch.dict(sys.modules, {'scripts.p1_probes': Mock(PROBES=probes)}),
              patch.object(p1_mutations, 'mutant', side_effect=[
                  'detected', 'wrong_assertion', 'survived', RuntimeError(), 'detected', 'detected'])):
            result = p1_mutations.mutations()
        self.assertFalse(result['ok'])
        self.assertEqual(result['killed'], 3)
        self.assertEqual(result['results']['salt'], 'baseline_failed')
