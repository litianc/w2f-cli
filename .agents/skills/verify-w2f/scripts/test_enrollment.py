"""A failed final browser check must never inherit an earlier feature pass."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import enrollment


class EnrollmentVerdict(unittest.TestCase):
    def test_final_browser_failure_records_failed_and_still_cleans(self):
        # This tests only the verification coordinator's failure verdict.
        # Actual business paths are exercised by enrollment.py's real fixture.
        with tempfile.TemporaryDirectory() as directory:
            run=Path(directory)
            (run/'evidence').mkdir()
            data=dict(release='a'*40)
            with patch.object(enrollment.control,'launch',return_value=str(run)), \
                 patch.object(enrollment.control,'owned',return_value=(run,data)), \
                 patch.object(enrollment,'drive',return_value=dict(result='passed',cases=[])), \
                 patch.object(enrollment.control,'drive',side_effect=RuntimeError('Browser failed')), \
                 patch.object(enrollment.control,'cleanup',return_value=dict(result='cleaned')) as cleanup, \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError,'Browser failed'):
                    enrollment.main()
            evidence=json.loads((run/'evidence/enrollment.json').read_text())
            self.assertEqual(evidence['result'],'failed')
            self.assertEqual(evidence['cleanup'],'cleaned')
            cleanup.assert_called_once_with(run)


if __name__=='__main__':
    unittest.main()
