"""Offline SQLCipher comparison by default. Live mode requires a private manifest."""

import argparse
from functools import partial
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integrations.shadow_compare import Difference, Peer, Report, number, p0, run


def environment(root):
    # Hints creates schema/ before the first P0 snapshot. Create its parent with
    # explicit private permissions even when the caller uses umask 022.
    scratch = root / 'cli'
    scratch.mkdir(mode=0o700)
    # Even a CLI wrapper probing native() cannot reach the peer via inherited routing.
    return dict(PATH='/usr/bin:/bin', HOME=str(root), TMPDIR=str(root),
                XDG_CONFIG_HOME=str(root / 'config'), XDG_CACHE_HOME=str(root / 'cache'),
                W2F_READERD_DISABLE='1', W2F_SNAPSHOT_DIR=str(scratch), W2F_READERD_RUNTIME=str(root / 'disabled'),
                PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')


def synthetic(report):
    from scripts.p1_fixture import Fixture

    with Fixture() as f:
        env = environment(f.root)
        payload = (json.dumps([str(f.root), f.keys]) + '\n').encode()
        command = [sys.executable, '-m', 'scripts.p1_fixture']
        with subprocess.Popen([*command, 'serve'], env=env, stdin=subprocess.PIPE,
                              cwd=Path(__file__).resolve().parents[1],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
                peer = Peer(f.runtime, fallback=False)
                deadline = time.monotonic() + 8
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        if peer.path.stat().st_mode != stat.S_IFSOCK | 0o600:
                            time.sleep(.02)
                            continue
                        with peer.connect():
                            if peer.process.pid != proc.pid:
                                raise RuntimeError
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        time.sleep(.02)
                else:
                    raise RuntimeError
                run(report, peer, partial(p0, command, env, payload), {'probe': 0}, f)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(3)
                    except subprocess.TimeoutExpired:
                        proc.kill()


def live(report, manifest):
    info = manifest.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError
    data = json.loads(manifest.read_text())
    cli, runtime, config = (Path(data[key]) for key in ('cli', 'runtime', 'reader_config'))
    cursors = data['cursors']
    if (not all(p.is_absolute() for p in (cli, runtime, config))
            or cli.name != 'rion-wechat-cli' or not config.is_file()
            or not isinstance(cursors, dict) or not cursors or len(cursors) > 10
            or not all(k.strip() and number(v) for k, v in cursors.items())):
        raise ValueError
    with tempfile.TemporaryDirectory(prefix='shadow-') as tmp:
        env = environment(Path(tmp))
        env['RION_WECHAT_READER_CONFIG'] = str(config)
        run(report, Peer(runtime, fallback=False), partial(p0, [str(cli)], env), cursors)


def interrupt(*_):
    raise KeyboardInterrupt


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '{"status":"invalid_options","comparison_ok":false}\n')


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--config', type=Path)
    args = parser.parse_args()
    report = Report(args.live)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        if sys.platform != 'darwin':
            status = 'requires_darwin'
        elif args.live != bool(args.config):
            status = 'invalid_options'
        else:
            if args.live:
                live(report, args.config)
            else:
                synthetic(report)
            status = 'complete'
    except Difference as exc:
        report.errors.update(exc.fields)
        status = 'difference'
    except KeyboardInterrupt:
        status = 'interrupted'
    except MemoryError:
        status = 'rss_limit'
    except Exception:
        status = 'reader_or_configuration_failure'
    result = report.summary(status)
    print(json.dumps(result), flush=True)
    return 0 if result['comparison_ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
