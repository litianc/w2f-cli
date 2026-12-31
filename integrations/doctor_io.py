"""Isolated self-test. No engine import, account discovery or shared endpoint."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace

from . import snapshot_io


def check_io():
    if sys.platform != 'darwin':
        return snapshot_io.doctor()
    report = dict(ok=False)
    try:
        with tempfile.TemporaryDirectory(prefix='w2-') as tmp:
            root = Path(tmp)
            report = snapshot_io.doctor(root)
            report['ok'] = (report['ok'] and report.get('residue') == 0
                            and loopback(root, report) and not any(root.rglob('snap-*')))
    except Exception:
        report.update(ok=False, reason='synthetic_probe_failed')
    return report


def loopback(root, report):
    import sqlcipher3
    from . import readerd
    from .kqueue_watch import VNodes
    from .readerd_client import Client

    runtime = root / 'r'
    config = root / 'fixture'
    config.touch()
    path = root / 'message.db'
    secret = os.urandom(32).hex()
    engine = SimpleNamespace(
        DatabaseSet=lambda _: SimpleNamespace(
            config_path=config, keys_path=config, message_dbs=[path],
            self_username='', contact_index=dict, key_spec_for=lambda _: {'key': secret},
            validated_key_spec=lambda spec, _: spec),
        sqlcipher_driver=lambda: (sqlcipher3, None), json_safe=lambda v: v,
        message_table=lambda _: 'Msg_probe', message_projection=lambda *_: '*',
        decode_message_content=lambda _: '', visible_message_content=lambda *_: '',
        time_iso=str, message_kind=lambda *_: 'text',
    )

    @contextmanager
    def observe(copy):
        tail = Path(str(copy) + '-wal')
        shm = Path(str(copy) + '-shm')
        before = copy.read_bytes(), tail.read_bytes()
        yield
        report['uds_unchanged'] = before == (copy.read_bytes(), tail.read_bytes())
        report['uds_no_shm'] = not shm.exists()

    with closing(sqlcipher3.connect(str(path), isolation_level=None)) as writer:
        writer.execute(f"""PRAGMA key="x'{secret}'" """)
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE Name2Id(user_name)')
        writer.execute('CREATE TABLE Msg_probe(local_id INTEGER PRIMARY KEY, create_time INTEGER)')
        with closing(VNodes()) as nodes:
            nodes.bind([path])
            writer.execute('INSERT INTO Msg_probe VALUES(1, 10)')
            events, _ = nodes.poll(2)
            report['kqueue'] = Path(str(path) + '-wal') in events
        with readerd.singleton(runtime) as address:
            service = readerd.Service(engine, config, runtime)
            service.sources()
            service.db.observe_snapshot = observe
            with readerd.endpoint(address, service) as server:
                thread = threading.Thread(target=server.serve_forever, args=(.05,))
                thread.start()
                try:
                    client = Client(runtime, timeout=3, fallback=False)
                    page = client.page(talker='probe')
                    report['uds'] = [r['local_id'] for r in page['messages']] == [1]
                    report['uds_zero_write'] = (report['uds_no_shm'] and report['uds_unchanged']
                                                and service.stats['clones'] == 1)
                finally:
                    service.stop.set()
                    server.shutdown()
                    thread.join()
            service.invalidate()
        report['uds_cleanup'] = not address.exists() and not list(runtime.glob('snap-*-*'))
    return all(report[k] for k in ('uds', 'uds_zero_write', 'kqueue', 'uds_cleanup'))
