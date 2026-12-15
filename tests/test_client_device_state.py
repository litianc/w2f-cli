"""Run the portable device contract on the actual host, including Windows."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = "import runpy; runpy.run_module('client', run_name='__main__', alter_sys=True)"
NO_FCNTL = "import sys; sys.modules['fcntl']=None; "
WIN_PARSER = NO_FCNTL + "import client.mac_service; sys.platform='win32'; "


def add_extra_reader(path):
    import win32security as security
    sid = security.ConvertSidToStringSid(security.GetFileSecurity(
        str(path), security.OWNER_SECURITY_INFORMATION).GetSecurityDescriptorOwner())
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f'D:P(A;OICI;FA;;;{sid})(A;;FR;;;SY)', 1)
    security.SetFileSecurity(str(path), security.DACL_SECURITY_INFORMATION, sd)


class DeviceState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'private'

    def cli(self, *args, prefix='', rc=0):
        p = subprocess.run([sys.executable, '-c', prefix + CLI, '--state-dir', self.root, *args],
                           text=True, encoding='utf-8', capture_output=True, timeout=15)
        self.assertNotIn('Traceback', p.stderr)
        self.assertEqual(p.returncode, rc, p.stderr)
        return p

    def test_all_commands_registered_with_or_without_platform_selection(self):
        for prefix in (NO_FCNTL, WIN_PARSER):
            for cmd in ('pair', 'pair-status', 'pair-sources', 'relay'):
                with self.subTest(prefix=prefix, cmd=cmd):
                    self.assertIn(cmd, self.cli(cmd, '--help', prefix=prefix).stdout)
        self.assertFalse(self.root.exists())

    def test_windows_selection_keeps_legacy_commands_and_rejects_mac_before_writes(self):
        for action in ('status', 'install'):
            response = self.cli('mac', action, '--json', prefix=WIN_PARSER, rc=1)
            self.assertEqual(json.loads(response.stdout)['error']['code'], 'unsupported_platform')
            self.assertFalse(self.root.exists())
        initial = self.cli('init', '--reader', sys.executable, '--account', 'fixture', prefix=WIN_PARSER)
        current = self.cli('status', prefix=WIN_PARSER)
        self.assertEqual(json.loads(current.stdout)['device_id'], json.loads(initial.stdout)['device_id'])

    def test_interval_and_rounds_are_usage_errors_before_any_io(self):
        for args, flag in [(('--interval', '0'), '--interval'), (('--interval', '3601'), '--interval'),
                           (('--rounds', '1'), '--rounds'), (('--interval', '1', '--rounds', '0'), '--rounds')]:
            with self.subTest(args=args):
                p = self.cli('relay', *args, rc=2)
                self.assertIn(flag, p.stderr.splitlines()[-1])
                self.assertNotIn('local_state_error', p.stdout)
                self.assertFalse(self.root.exists())

    def test_protocols_are_distinct(self):
        version = self.cli('--version', prefix=NO_FCNTL).stdout
        for value in ('0.4.0-dev.1', 'w2f-text-ingest-v1', '/api/v05', 'relay-v1', 'snapshot'):
            self.assertIn(value, version)

    def test_missing_backend_refuses_before_creation(self):
        from client import device_state
        from client.collector import CollectionError
        with patch.object(device_state, '_backend', side_effect=ImportError):
            with self.assertRaises(CollectionError) as error:
                with device_state.locked(self.root, create=True):
                    self.fail('unlocked')
        self.assertEqual(error.exception.code, 'state_protection_unavailable')
        self.assertFalse(self.root.exists())

    def test_unsafe_ticket_cannot_initialize_state(self):
        ticket = self.root.parent / 'ticket'
        ticket.write_text(json.dumps(dict(pairing_id="00000000-0000-4000-8000-000000000001", code="000001")))
        if os.name == 'nt':
            add_extra_reader(ticket)
        else:
            ticket.chmod(0o644)
        result = self.cli('pair', '--reader', sys.executable, '--url', 'https://127.0.0.1:1',
                          '--ca-file', ticket, '--code-file', ticket, rc=1)
        self.assertEqual(json.loads(result.stdout)['error']['code'], 'pairing_directory')
        self.assertFalse(self.root.exists())

    def test_exclusive_across_processes_and_killed_owner_releases(self):
        from client.device_state import locked
        from client.collector import CollectionError
        program = """
import sys
from pathlib import Path
from client.device_state import locked
with locked(Path(sys.argv[1]), create=True):
    print("held", flush=True)
    sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, '-c', program, self.root], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), 'held')
                with self.assertRaises(CollectionError) as error:
                    with locked(self.root):
                        self.fail('second writer entered')
                self.assertEqual(error.exception.code, 'state_busy')
                p = self.cli('relay', '--cleanup-only', prefix=NO_FCNTL, rc=1)
                self.assertEqual(json.loads(p.stdout)['error']['code'], 'state_busy')
            finally:
                child.kill()
                child.communicate(timeout=10)
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with locked(self.root):
                raise RuntimeError('abort')
        with locked(self.root):
            self.assertEqual(list(self.root.glob('*.sqlite3')), [])

    def test_atomic_write_interruption_preserves_previous_proof(self):
        from client.device_state import locked, atomic_write
        with locked(self.root, create=True):
            path = self.root / 'pairing.json'
            atomic_write(path, b'first')
            with patch('os.replace', side_effect=OSError):
                with self.assertRaises(OSError):
                    atomic_write(path, b'second')
            self.assertEqual(path.read_bytes(), b'first')
            self.assertEqual(list(self.root.glob('*.tmp')), [])
            atomic_write(path, b'third')
            self.assertEqual(path.read_bytes(), b'third')
            if os.name == 'nt':
                import win32security as security
                from client.device_state import backend, database_path
                owner = backend().owner
                for item in (path, database_path(self.root)):
                    sd = security.GetFileSecurity(str(item), security.OWNER_SECURITY_INFORMATION |
                                                  security.DACL_SECURITY_INFORMATION)
                    self.assertEqual(sd.GetSecurityDescriptorOwner(), owner)
                    self.assertTrue(sd.GetSecurityDescriptorControl()[0] & 0x1000)  # protected DACL
                    acl = sd.GetSecurityDescriptorDacl()
                    self.assertEqual(acl.GetAceCount(), 1)
                    self.assertEqual(acl.GetAce(0)[2], owner)

    def test_unsafe_directory_and_files_refused_before_writes(self):
        from client.device_state import locked, atomic_write
        from client.collector import CollectionError
        with locked(self.root, create=True):
            atomic_write(self.root / 'pairing.json', b'{}')
        outside = self.root.parent / 'target'
        outside.write_bytes(b'original')
        db = self.root / 'relay.sqlite3'
        os.link(outside, db)
        self.cli('relay', '--cleanup-only', rc=1)
        self.assertEqual(outside.read_bytes(), b'original')
        db.unlink()
        if os.name == 'nt':
            add_extra_reader(self.root)
        else:
            for target in ('relay.sqlite3', 'relay.sqlite3-journal', 'device.key'):
                link = self.root / target
                link.symlink_to(outside)
                self.cli('relay', '--cleanup-only', rc=1)
                link.unlink()
                self.assertFalse(db.exists())
            (self.root / 'pairing.json').chmod(0o644)
            self.cli('relay', '--cleanup-only', rc=1)
            (self.root / 'pairing.json').chmod(0o600)
            self.root.chmod(0o755)
        with self.assertRaises(CollectionError):
            with locked(self.root):
                self.fail('unsafe permissions')
        self.assertFalse(db.exists())
        self.assertEqual(outside.read_bytes(), b'original')
