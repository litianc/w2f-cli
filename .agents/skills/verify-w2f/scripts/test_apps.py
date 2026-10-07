"""Coordinator errors must preserve failed verdicts and scoped cleanup."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import apps


class ApplicationVerdict(unittest.TestCase):
    def test_doctor_and_final_dashboard_failures_are_not_reported_as_passes(self):
        # Business proof remains in apps.py's real stack. These substitutions
        # only test the coordinator when its own health/diagnostics fail.
        for stage in ('doctor', 'dashboard'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                run=Path(directory)
                (run/'evidence').mkdir()
                error=RuntimeError(stage+' failed')
                with patch.object(apps.control,'launch',return_value=str(run)), \
                     patch.object(apps.control,'owned',return_value=(run,{})), \
                     patch.object(apps.control,'doctor',side_effect=error if stage=='doctor' else None), \
                     patch.object(apps,'drive',return_value=dict(result='passed',cases=[])), \
                     patch.object(apps.control,'drive',side_effect=error), \
                     patch.object(apps.e2e,'command',side_effect=OSError('Diagnostics failed')), \
                     patch.object(apps.control,'cleanup') as cleanup, \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError,stage+' failed'):
                        apps.main()
                self.assertEqual(json.loads((run/'evidence/apps.json').read_text())['result'],'failed')
                self.assertEqual(json.loads((run/'evidence/apps-diagnostics.json').read_text()),dict(error_type='OSError'))
                cleanup.assert_called_once_with(run)


if __name__=='__main__':
    unittest.main()
