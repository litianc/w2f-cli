"""Synthetic reader executable for client CLI tests."""
import os
from pathlib import Path
import sys


def make_reader(root: Path, source: str, **variables) -> tuple[Path, dict[str, str]]:
    env = {**os.environ, **variables}
    if os.name == 'nt':
        env['CLIENT_TEST_PYTHON'] = sys.executable
        (root / 'reader.py').write_text(source, encoding='utf-8')
        reader = root / 'reader.cmd'
        # Keep the batch file ASCII even if the fixture path contains Unicode.
        reader.write_bytes(b'@"%CLIENT_TEST_PYTHON%" "%~dp0reader.py" %*\r\n')
    else:
        reader = root / 'reader'
        reader.write_text(f'#!{sys.executable}\n' + source, encoding='utf-8')
        reader.chmod(0o700)
    return reader, env
