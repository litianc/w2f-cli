"""Local reader client. Only transport and negotiation failures permit P0."""

import json
import os
import socket
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path


class RPCError(RuntimeError):
    pass


class Unavailable(OSError):
    pass


def checked_page(page):
    if (
        not isinstance(page, dict)
        or page.get('contract') != 'ordered_sync_v1'
        or not isinstance(page.get('messages'), list)
        or type(page.get('through_local_id')) is not int
        or type(page.get('has_more')) is not bool
        or 'next' not in page
    ):
        raise RPCError('invalid_page')
    return page


class Client:
    def __init__(self, runtime, cli='rion-wechat-cli', timeout=12):
        self.path = Path(runtime) / 'reader.sock'
        self.cli, self.timeout = cli, timeout

    @contextmanager
    def connect(self):
        for path, mode in ((self.path.parent, stat.S_IFDIR | 0o700), (self.path, stat.S_IFSOCK | 0o600)):
            info = path.lstat()
            if info.st_uid != os.getuid() or info.st_mode != mode:
                raise RPCError('unsafe_endpoint')
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(self.timeout)
            sock.connect(str(self.path))
            with sock.makefile('rb') as stream:
                yield sock, stream

    def _call(self, channel, method, params):
        sock, stream = channel
        sock.sendall(
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode() + b'\n'
        )
        line = stream.readline()
        if not line.endswith(b'\n'):
            raise Unavailable
        try:
            response = json.loads(line)
            if response['jsonrpc'] != '2.0' or response['id'] != 1:
                raise ValueError
            if 'error' in response:
                code = response['error']['message']
                if method == 'capabilities' and code == 'method_not_found':
                    raise Unavailable
                raise RPCError(code)
            return response['result']
        except (KeyError, TypeError, ValueError):
            if method == 'capabilities':
                raise Unavailable from None
            raise RPCError('invalid_response') from None

    def call(self, method, **params):
        with self.connect() as channel:
            return self._call(channel, method, params)

    def _require(self, channel, feature):
        caps = self._call(channel, 'capabilities', {})
        if (
            not isinstance(caps, dict)
            or not isinstance(caps.get('contracts'), list)
            or 'ordered_sync_v1' not in caps['contracts']
            or (
                feature
                and (not isinstance(caps.get('features'), list) or feature not in caps['features'])
            )
        ):
            raise Unavailable

    @contextmanager
    def _negotiated(self, feature):
        try:
            with self.connect() as channel:
                self._require(channel, feature)
                try:
                    yield channel
                except OSError:
                    # A failed read after negotiation is not an invitation
                    # to bypass an uncovered shard through an older CLI.
                    raise RPCError('connection_lost') from None
        except OSError:
            raise Unavailable from None

    def _p0(self, params):
        args = [str(self.cli), 'sync-page']
        for key in (
            'talker',
            'after_local_id',
            'through_local_id',
            'page_after_time',
            'page_after_local_id',
            'limit',
        ):
            if params.get(key) is not None:
                args.extend(['--' + key.replace('_', '-'), str(params[key])])
        proc = subprocess.run(args, check=False, capture_output=True, timeout=self.timeout)
        try:
            result = json.loads(proc.stdout)
            if proc.returncode or result['ok'] is not True:
                raise RPCError('p0_failed')
            return checked_page(result['data'])
        except (ValueError, KeyError, TypeError):
            raise RPCError('p0_failed') from None

    def page(self, **params):
        try:
            with self._negotiated(None) as channel:
                return checked_page(self._call(channel, 'sync.page', params))
        except Unavailable:
            return self._p0(params)

    def batch(self, requests):
        try:
            with self._negotiated('sync_batch_v1') as channel:
                batches = self._call(channel, 'sync.batch', {'requests': requests})
                if (
                    not isinstance(batches, list)
                    or len(batches) != len(requests)
                    or not all(isinstance(p, list) and p for p in batches)
                ):
                    raise RPCError('invalid_batch')
                return [[checked_page(page) for page in pages] for pages in batches]
        except Unavailable:
            return [self._drain(dict(r)) for r in requests]

    def _drain(self, params):
        pages = []
        base = params.get('after_local_id', 0)
        high = params.get('through_local_id')
        while True:
            page = self._p0(params)
            if high is None:
                high = page['through_local_id']
            if page['through_local_id'] != high or not base <= high < 2**63:
                raise RPCError('invalid_page')
            pages.append(page)
            nxt = page['next']
            if nxt is None and not page['has_more']:
                return pages
            previous = params.get('page_after_time')
            if (
                not isinstance(nxt, dict)
                or type(nxt.get('time')) is not int
                or type(nxt.get('local_id')) is not int
                or not 0 <= nxt['time'] < 2**63
                or not base < nxt['local_id'] <= high
                or (
                    previous is not None
                    and (nxt['time'], nxt['local_id'])
                    <= (previous, params.get('page_after_local_id', 0))
                )
            ):
                raise RPCError('invalid_page')
            if not page['has_more']:
                return pages
            params.update(
                through_local_id=high,
                page_after_time=nxt['time'],
                page_after_local_id=nxt['local_id'],
            )

    def subscribe(self, talkers):
        try:
            with self._negotiated('change_stream_v1') as channel:
                if self._call(channel, 'watch.subscribe', {'talkers': talkers}) != {'subscribed': True}:
                    raise RPCError('invalid_response')
                sock, stream = channel
                sock.settimeout(None)
                for line in stream:
                    event = json.loads(line)
                    if event.get('method') != 'watch.change':
                        raise RPCError(event['params']['message'])
                    yield event['params']
                raise RPCError('stream_closed')
        except Unavailable:
            with subprocess.Popen(
                [self.cli, 'watch-changes'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            ) as proc:
                try:
                    for line in proc.stdout:
                        yield json.loads(line)
                    raise RPCError('p0_closed')
                finally:
                    proc.terminate()
