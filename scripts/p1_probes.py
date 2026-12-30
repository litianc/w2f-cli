"""Protocol assertions shared by the baseline and disposable mutants."""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import socket
from unittest.mock import patch

from integrations import readerd, snapshot_io as io
from integrations.shard_router import ReadError
from scripts.p1_fixture import Fixture, enqueue, insert, open_cipher


class Violation(AssertionError):
    pass


def require(condition, code):
    if not condition:
        raise Violation(code)


def clone_order():
    with Fixture() as f:
        names = []
        clone = io.clone

        def trace(fd, directory, name):
            names.append(name)
            clone(fd, directory, name)

        with patch.object(io, 'clone', trace), io.snapshot(f.source, f.runtime, allow_copy=False):
            require(names == ['snap.db', 'snap.db-wal'], 'clone_order')


def fence(empty):
    with Fixture() as f:
        if empty:
            f.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        wal = Path(str(f.source) + '-wal')
        if (wal.stat().st_size == 0) != empty:
            raise RuntimeError('fixture_wal')
        clone = io.clone
        injections = 0

        def race(fd, directory, name):
            nonlocal injections
            clone(fd, directory, name)
            if name.endswith('-wal'):
                # Only corrupt the isolated clone after copying it.
                with os.fdopen(os.open(name, os.O_RDWR, dir_fd=directory), 'r+b') as out:
                    if empty:
                        out.write(bytes(32))
                    else:
                        out.seek(16)
                        value = out.read(1)[0]
                        out.seek(16)
                        out.write(bytes([value ^ 1]))
                injections += 1

        with patch.object(io, 'clone', race), patch.object(io, 'RETRIES', (0,)):
            try:
                with io.snapshot(f.source, f.runtime, allow_copy=False):
                    if injections != 1:
                        raise RuntimeError('no_injection')
                    raise Violation('empty_wal' if empty else 'salt')
            except io.SnapshotUnstable as exc:
                if str(exc) != 'wal_epoch_changed' or injections != 1:
                    raise


def zero_write():
    with Fixture() as f:
        f.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        f.writer.execute('INSERT INTO Msg_noise VALUES(zeroblob(4194304))')
        forbidden = str(f.source) + '-shm'
        touches = []
        checks = []

        def guard(fn):
            def checked(path, *args, **kwargs):
                if str(path) == forbidden:
                    touches.append(1)
                    raise Violation('source_shm')
                return fn(path, *args, **kwargs)
            return checked

        with (patch('os.open', guard(os.open)), patch('os.stat', guard(os.stat)),
              patch('os.lstat', guard(os.lstat)), patch('io.open', guard(open)),
              patch('builtins.open', guard(open))):
            with io.snapshot(f.source, f.runtime, allow_copy=False) as copy:
                tail = Path(str(copy) + '-wal')
                size = tail.stat().st_size
                if size < 4194304:
                    raise RuntimeError('short_wal')
                shm = Path(str(copy) + '-shm')
                before = hashlib.sha256(copy.read_bytes()).digest()
                checks.append(shm.exists())
                with closing(open_cipher(copy, f.keys['a.db']['key'])) as db:
                    io.configure(db)
                    if db.execute('SELECT length(n) FROM Msg_noise').fetchone() != (4194304,):
                        raise RuntimeError('missing_payload')
                    checks.append(shm.exists())
                checks.append(shm.exists())
                after = hashlib.sha256(copy.read_bytes()).digest()
                require(before == after, 'no_checkpoint')
        residue = len(list(f.runtime.glob('snap-*')))
        require(not any(checks) and not touches and not residue, 'cleanup')
        return dict(ok=True, wal_bytes=size, sha256_unchanged=before == after, clone_shm=sum(checks),
                    source_shm_touches=len(touches), residue=residue)


def uid():
    left, right = socket.socketpair()
    with left, right:
        if readerd.peer_uid(left) != os.getuid():
            raise RuntimeError('peer_fixture')
        with patch.object(readerd, 'peer_uid', return_value=os.getuid() + 1):
            require(not readerd.Server.verify_request(None, left, None), 'peer_uid')


def rotation():
    with Fixture() as f:
        insert(f.writer, 1)
        insert(f.writer, 3)
        service = f.service()
        params = dict(talker='probe', after_local_id=0, limit=1)

        def collect():
            page = service.dispatch('sync.page', params)
            high = page['through_local_id']
            if high != params.get('through_local_id', high):
                raise Violation('ceiling')
            rows = page['messages']
            require(all(params['after_local_id'] < r['local_id'] <= high for r in rows), 'bounds')
            enqueue(f.queue, rows)
            if page['has_more']:
                params.update(through_local_id=high, page_after_time=page['next']['time'],
                              page_after_local_id=page['next']['local_id'])
            else:
                params.clear()
                params.update(talker='probe', after_local_id=high, limit=1)
            return page['has_more']

        if not collect() or params['through_local_id'] != 3:
            raise RuntimeError('first_page')
        new = f.add('b.db')
        key = f.keys.pop('b.db')
        insert(new, 2)
        insert(f.writer, 4)
        insert(new, 5)
        frozen = params.copy()
        try:
            collect()
        except ReadError as exc:
            if exc.code != 'shard_uncovered':
                raise
        else:
            raise Violation('uncovered')
        require(frozen == params and list(f.queue.execute('SELECT id FROM pending')) == [(1,)], 'cursor')
        f.keys['b.db'] = key
        f.config.write_bytes(b'refresh')
        for high in (3, 5):
            for _ in range(6):
                if not collect():
                    break
            require(params['after_local_id'] == high, 'ceiling')
            require(list(f.queue.execute('SELECT id FROM pending ORDER BY rowid'))
                    == [(i,) for i in range(1, high + 1)], 'rotation')
        return dict(ok=True, error_observed='shard_uncovered', frozen=True, first_high=3,
                    final_high=5, enqueued=5, missing=0, overbound=0)


def clamp():
    with Fixture() as f:
        insert(f.writer, 1)
        new = f.add('b.db')
        service = f.service()
        service.sources()
        visit = service.db.snapshot_shard
        injected = False

        @contextmanager
        def race(path, **options):
            nonlocal injected
            with visit(path, **options) as conn:
                yield conn
            if not injected and path == f.source:
                insert(f.writer, 2)
                insert(new, 3)
                injected = True

        with patch.object(service.db, 'snapshot_shard', race):
            page = service.dispatch('sync.page', dict(talker='probe'))
        if not injected or page['through_local_id'] != 3:
            raise RuntimeError('race_failed')
        require([r['local_id'] for r in page['messages']] == [1, 2, 3], 'clamp')


PROBES = dict(clone_order=clone_order, salt=lambda: fence(False), no_checkpoint=zero_write,
              empty_wal=lambda: fence(True), peer_uid=uid, clamp=clamp, uncovered=rotation)
