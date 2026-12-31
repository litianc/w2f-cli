"""Media RPC implementation. Called under the same lock as message scans."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
import re
import time

if __package__:
    from .poll_guard import fingerprint
    from .reader_files import read_file
    from .reader_forward import read_forward
    from .reader_images import read_images
    from .reader_voice import read_voice
    from .shard_router import ReadError
else:
    from poll_guard import fingerprint
    from reader_files import read_file
    from reader_forward import read_forward
    from reader_images import read_images
    from reader_voice import read_voice
    from shard_router import ReadError


READERS = dict(image=read_images, file=read_file, voice=read_voice, forward=read_forward)
MISSING = {'image_source_missing', 'file_source_missing', 'forward_source_missing',
           'forward_item_missing', 'voice_resource_missing'}


def request(kind, talker, local_id, create_time, server_id=0, item_path=None, pending_file_metadata=None, indexed_only=False):
    if (type(indexed_only) is not bool or kind not in READERS or not isinstance(talker, str) or not talker.strip()
            or any(type(n) is not int or not 0 <= n < 2**63 for n in (local_id, create_time, server_id))
            or not local_id or (kind == 'forward' and not re.fullmatch(r'\d+(?:\.\d+)*', item_path or ''))
            or (pending_file_metadata is not None and not isinstance(pending_file_metadata, str))):
        raise ValueError
    return SimpleNamespace(kind=kind, talker=talker, local_id=local_id, create_time=create_time,
                           server_id=server_id, item_path=item_path, indexed_only=indexed_only, pending_file_metadata=pending_file_metadata)


class Batch:
    """Pin a shard once per batch. Only hardlink may survive a successful RPC.

    Lease's timer closes the connection and removes its directory even when
    no further requests arrive. The reference retained here cannot extend it.
    """

    def __init__(self):
        self.index = None

    def close(self):
        if self.index:
            _, _, _, stack = self.index
            self.index = None
            # Closing an idle, already expired generator is normal eviction.
            try:
                stack.close()
            except ReadError as exc:
                if exc.code != 'lease_timeout':
                    raise

    def resolve(self, source, requests):
        try:
            if not isinstance(requests, list) or not 1 <= len(requests) <= 128:
                raise ValueError
            items = [request(**item) for item in requests]
        except (ValueError, TypeError):
            self.close()
            raise ReadError('invalid_params') from None

        deadline = time.monotonic() + 5
        opened = {}
        db = source.db
        with ExitStack() as stack:
            @contextmanager
            def connect(path):
                path = Path(path)
                if path.name == 'hardlink.db':
                    before = fingerprint(path)
                    if self.index:
                        key, version, lease, _ = self.index
                        if key != path or version != before or lease.expired():
                            self.close()
                    if not self.index:
                        owner = ExitStack()
                        lease = owner.enter_context(source.snapshot_shard(path))
                        self.index = path, before, lease, owner
                        source.stats['hardlink_snapshots'] += 1
                        if fingerprint(path) != before:
                            raise ReadError('snapshot_unstable')
                    else:
                        source.stats['hardlink_hits'] += 1
                    yield self.index[2]
                else:
                    if path not in opened:
                        opened[path] = stack.enter_context(source.snapshot_shard(path, drain=True))
                    yield opened[path]

            stack.callback(setattr, db, 'connect', db.connect)
            db.connect = connect
            results = []
            for args in items:
                if time.monotonic() >= deadline:
                    raise ReadError('lease_timeout')
                try:
                    value = READERS[args.kind](source.reader, db, args)
                except source.reader.ReaderError as exc:
                    self.close()
                    if exc.code not in MISSING:
                        raise ReadError('media_invalid') from None
                    value = dict(contract=args.kind + '_resource_v1', talker=args.talker,
                                 local_id=args.local_id, server_id=args.server_id, create_time=args.create_time,
                                 item_path=args.item_path, resources=[], missing=True)
                results.append(value)
            if time.monotonic() >= deadline or (self.index and self.index[2].expired()):
                raise ReadError('lease_timeout')
            if self.index and fingerprint(self.index[0]) != self.index[1]:
                raise ReadError('snapshot_unstable')
            if source.signature() != source.version:
                raise ReadError('snapshot_unstable')
            return source.reader.json_safe(results)
