"""Each mutation executes from its own disposable Python package and process."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


MUTATIONS = {
    'clone_order': ('snapshot_io',
        """clone(db, directory, target.name)
                    if wal is not None:
                        clone(wal, directory, target.name + '-wal')""",
        """if wal is not None:
                        clone(wal, directory, target.name + '-wal')
                    clone(db, directory, target.name)"""),
    'salt': ('snapshot_io', 'return WAL_VALID, header',
             'return WAL_VALID, header[:16] + header[24:]'),
    'no_checkpoint': ('snapshot_io', '    no_checkpoint(conn)\n', '    pass\n'),
    'empty_wal': ('snapshot_io', 'if _wal(copy) != state or _wal(wal) != state:',
                  'if state[0] != WAL_EMPTY and (_wal(copy) != state or _wal(wal) != state):'),
    'peer_uid': ('readerd', 'return peer_uid(request) == os.getuid()', 'return True'),
    'clamp': ('shard_router', 'if len(changed) >= 2:', 'if False:'),
    'uncovered': ('readerd', "if attempt or self.warning not in",
        """if self.warning == 'shard_uncovered':
                    return [[dict(messages=[], contract='ordered_sync_v1', has_more=False,
                                  through_local_id=requests[0].through_local_id, next=None)]]
                if attempt or self.warning not in"""),
}


def mutant(name):
    module, original, replacement = MUTATIONS[name]
    with tempfile.TemporaryDirectory(prefix='mutant-') as tmp:
        src = Path(__file__).resolve().parents[1] / 'integrations'
        dst = Path(tmp) / 'integrations'
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (dst / '__init__.py').touch()
        target = dst / (module + '.py')
        text = target.read_text()
        if text.count(original) != 1:
            return 'invalid_patch'
        target.write_text(text.replace(original, replacement))
        proc = subprocess.run([sys.executable, '-c', """
import sys
sys.path.insert(0, sys.argv[1])
from scripts.p1_probes import PROBES, Violation
try:
    PROBES[sys.argv[2]]()
except Violation as exc:
    if str(exc) == sys.argv[2]:
        print('detected')
    else:
        print('wrong_assertion')
else:
    print('survived')
""", tmp, name], cwd=src.parent, timeout=20, capture_output=True)
        if not proc.returncode and proc.stdout.strip() in (b'detected', b'survived', b'wrong_assertion'):
            return proc.stdout.strip().decode()
        return 'infrastructure_error'


def mutations():
    from scripts.p1_probes import PROBES
    result = {}
    for name in MUTATIONS:
        try:
            PROBES[name]()
        except Exception:
            result[name] = 'baseline_failed'
            continue
        try:
            result[name] = mutant(name)
        except Exception:
            result[name] = 'infrastructure_error'
    count = list(result.values()).count('detected')
    return dict(ok=count == len(result) == 7, results=result, killed=count, total=len(result),
                kill_rate=count / len(result))
