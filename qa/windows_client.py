"""Recheck the Windows client on the same native runner as the full QA suite."""
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
import tempfile

from qa.run import run_group


def check_rounds(checks):
    for module, minimum, rounds in (
        ('test_client_startup', 3, 1), ('test_client_device_state', 9, 1),
        ('test_client_device_https', 2, 1), ('test_client_collection', 11, 3),
        ('test_client_media', 7, 3), ('test_client_relay_media', 4, 3), ('test_client_recovery', 4, 3),
    ):
        prefix = 'unit.' + module
        first = [row for row in checks if row['id'].startswith(prefix + '.')]
        expected = {row['id'] for row in first}
        if len(expected) < minimum:
            raise SystemExit(f'Incomplete Windows inventory for {module}')
        for number in range(1, rounds + 1):
            # Each additional module run gets a new worker, guarded descendants and fixture root.
            rows = first if number == 1 else run_group('unit', timeout=300, check=prefix)
            for row in rows:
                print(f"round={number} {row['id']} {row['status']}", flush=True)
            if ({row['id'] for row in rows} != expected or len(rows) != len(expected)
                    or any(row['status'] != 'passed' for row in rows)):
                raise SystemExit(f'Incomplete or failed Windows round {number} for {module}')


def main():
    if os.name != 'nt' or sys.platform != 'win32' or sys.version_info[:2] != (3, 12):
        raise SystemExit('Native Windows Python 3.12 required')
    import win32api
    import win32file
    import win32security  # noqa: F401 - require the native security backend

    drive = Path(tempfile.gettempdir()).resolve().anchor
    if win32file.GetDriveType(drive) != 3 or win32api.GetVolumeInformation(drive)[4] != 'NTFS':
        raise SystemExit('The QA fixture directory must use local fixed NTFS storage')
    report = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    if report['platform'] != 'Windows' or report['commit'] != os.environ['GITHUB_SHA']:
        raise SystemExit('Unexpected first-round platform or checkout')
    print(f"Windows {sys.version.split()[0]} fixed NTFS pywin32={version('pywin32')} commit={report['commit']}")
    check_rounds(report['checks'])


if __name__ == '__main__':
    main()
