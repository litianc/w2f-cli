"""Darwin synthetic gates. Gate six always requires separate authorization."""

import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.stress_snapshot_io import exercise, options


def run(mode, rounds):
    gates = {}
    if sys.platform == 'darwin':
        from scripts.p1_mutations import mutations
        from scripts.p1_probes import rotation, zero_write
        from scripts.p1_noise import noise
        for name, probe in (
            ('concurrent', lambda: exercise(rounds)),
            ('mutations', mutations),
            ('rotation', rotation),
            ('zero_write', zero_write),
            ('noise', lambda: noise(mode)),
        ):
            try:
                gates[name] = probe()
            except Exception as exc:
                gates[name] = dict(ok=False, error=type(exc).__name__)
    else:
        for name in ('concurrent', 'mutations', 'rotation', 'zero_write', 'noise'):
            gates[name] = dict(ok=None, skipped='requires Darwin APFS and kqueue')
    ok = all(item['ok'] is True for item in gates.values())
    gates['device'] = dict(ok=None, skipped='manual authorization required')
    return dict(mode=mode, requested=rounds, synthetic_ok=ok, gates=gates)


if __name__ == '__main__':
    args = options('quick')
    report = run(args.mode, args.rounds)
    print(json.dumps(report))
    sys.exit(0 if report['synthetic_ok'] else 1)
