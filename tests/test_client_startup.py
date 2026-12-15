"""Run fresh CLI and discovery interpreters without POSIX file locks."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = "import runpy; runpy.run_module('client', run_name='__main__', alter_sys=True)"


class ClientStartup(unittest.TestCase):
    def without_fcntl(self, program, *args, expected=0):
        # sitecustomize and its QA guards still run before this process-local override.
        result = subprocess.run(
            [sys.executable, '-c', "import sys; sys.modules['fcntl'] = None\n" + program, *args],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=15,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        return result.stdout

    def test_help_init_and_status_without_fcntl(self):
        self.assertIn('collect', self.without_fcntl(CLI, '--help'))
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state'
            reader = Path(directory) / 'synthetic-reader'
            reader.touch()
            args = (CLI, '--state-dir', str(state))
            initial = json.loads(self.without_fcntl(*args, 'init', '--reader', str(reader),
                                                  '--account', 'synthetic-account'))
            current = json.loads(self.without_fcntl(*args, 'status'))
            self.assertEqual(initial['source_account'], 'synthetic-account')
            self.assertEqual(current['device_id'], initial['device_id'])
            self.assertEqual(current['pending_count'], 0)

    def test_mac_command_rejected_before_writes_without_fcntl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in ('status', 'install'):
                output = self.without_fcntl(
                    CLI, '--state-dir', str(root / 'state'), 'mac', command,
                    '--plist-dir', str(root / 'agents'), '--json', expected=1,
                )
                error = json.loads(output)['error']
                self.assertEqual(error['code'], 'unsupported_platform')
                self.assertIn('macOS', error['message'])
                self.assertEqual(list(root.iterdir()), [])

    def test_mac_tests_discover_without_fcntl(self):
        # Simulate only unittest platform selection. No Windows OS APIs are exercised.
        output = self.without_fcntl("""
import json
import unittest
from pathlib import Path
from qa.worker import EvidenceResult, PLATFORM_EXCLUSIONS
import client.mac_service  # Load the host's ssl backend before simulating platform selection.
sys.platform = 'win32'
loader = unittest.TestLoader()
suite = loader.discover(str(Path('tests').resolve()), pattern='test_mac_client_service.py')
if loader.errors or not suite.countTestCases():
    raise RuntimeError(loader.errors)
result = EvidenceResult()
suite.run(result)
expected = {'unit.' + name for name, platforms in PLATFORM_EXCLUSIONS.items()
            if name.startswith('test_mac_client_service.') and 'win32' in platforms}
if {row['id'] for row in result.checks} != expected:
    raise RuntimeError('Mac service test inventory differs from platform exclusions')
print(json.dumps(sorted({row['status'] for row in result.checks})))
""")
        self.assertEqual(json.loads(output), ['not_applicable'])


if __name__ == '__main__':
    unittest.main()
