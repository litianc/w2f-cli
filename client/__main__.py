"""Explicit-state CLI for the first local collection slice."""
import argparse
import json
import sqlite3
import sys

from w2f_protocol import ingest, relay as wire

from . import VERSION
from .collector import CollectionError, Collector
from .mac_service import register_mac_subparser, run_mac_command
from .upload import Uploader


def main():
    for pipe in (sys.stdout, sys.stderr):
        if hasattr(pipe, 'reconfigure'):
            pipe.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='v0.4.0 采集与端云上传 / v0.5 自托管配对')
    parser.add_argument('--version', action='version', version=(
        f"w2f legacy {VERSION} /api/v1 {ingest.VERSION} | self-hosted prototype {wire.API_PREFIX} {wire.PROTOCOL}"))
    parser.add_argument('--state-dir')
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init')
    init.add_argument('--reader', required=True)
    init.add_argument('--account', required=True)
    init.add_argument('--page-size', type=int, default=100)
    init.add_argument('--max-pending-bytes', type=int, default=64*1024*1024)
    enable = sub.add_parser('enable')
    enable.add_argument('--talker', required=True)
    collect = sub.add_parser('collect', help='执行一轮有界快照采集，不发送飞书或上传云端')
    collect.add_argument('--defer-unsupported', action='store_true', help='显式保留非文本源记录到本地待支持队列，继续采集文本；不上传附件或伪造确认')
    collect.add_argument('--text-only', action='store_true', help='严格仅采集普通文本；遇到非文本消息保留采集位置')
    collect.add_argument('--talker', action='append', help='只采集指定的已启用群，可重复')
    sub.add_parser('status')
    pending = sub.add_parser('pending')
    pending.add_argument('--after', type=int, default=0)
    pending.add_argument('--limit', type=int, default=100)
    deferred = sub.add_parser('deferred', help='查看保存在本地、尚未上传或投递的待支持源记录')
    deferred.add_argument('--after', type=int, default=0)
    deferred.add_argument('--limit', type=int, default=100)
    connect = sub.add_parser('connect')
    connect.add_argument('--credentials-file', required=True)
    connect.add_argument('--url', required=True)
    connect.add_argument('--ca-file', required=True)
    sub.add_parser('upload', help='每群最多上传一批文本，确认后保留恢复副本')
    sub.add_parser('retained')
    sub.add_parser('prune', help='核对云端代次后清理满七天的已确认副本')
    register = sub.add_parser('enroll', help='只读预检后使用一次性接入码登记；不开始采集')
    for option in ('reader','account','probe-talker','url','ca-file'):
        register.add_argument('--'+option,required=True)
    register.add_argument('--code-file',help='私有 JSON 文件，只有 code 字段；省略时隐藏输入')
    from client import pairing
    pairing.register(sub)
    relay = sub.add_parser("relay", help="按 v0.5 白名单同步增量文本、图片及文件，默认单轮")
    relay.add_argument("--media-ttl", type=int, default=1800, help="新媒体待补期限，1 至 1800 秒")
    relay.add_argument("--profile-mode", choices=('balanced','eco','fast'), default='balanced')
    relay.add_argument("--interval", type=int, help="持续运行的轮间秒数")
    relay.add_argument("--rounds", type=int, help="指定持续运行的轮数")
    relay.add_argument("--cleanup-only", action="store_true", help="离线清理到期待投")
    register_mac_subparser(sub)
    doctor = sub.add_parser('doctor', help='合成库快照自检，无需配置账号')
    doctor.add_argument('--check-io', action='store_true', required=True)
    a = parser.parse_args()
    if a.command == 'doctor':
        from integrations.doctor_io import check_io
        result = check_io()
        print(json.dumps(result))
        return 0 if result['ok'] else 1
    if a.command == 'relay':
        if not 1 <= a.media_ttl <= 1800:
            relay.error('--media-ttl 必须是 1 至 1800 的整数')
        if a.interval is not None and not 1 <= a.interval <= 3600:
            relay.error('--interval 必须是 1 至 3600 的整数')
        if a.rounds is not None and (a.rounds < 1 or a.interval is None):
            relay.error('--rounds 必须是正整数并与 --interval 一起使用')
    if a.command == 'mac':
        return run_mac_command(a)
    if not a.state_dir:
        parser.error('the following arguments are required: --state-dir')
    try:
        if a.command == "relay":
            from client.relay import run
            return run(a)
        if a.command in {'pair', 'pair-status', 'pair-sources'}:
            print(json.dumps(pairing.run(a), ensure_ascii=False))
            return 0
        collector = Collector(a.state_dir)
        if a.command == 'enroll':
            from client.enroll import enroll
            result = enroll(collector,a.reader,a.account,a.probe_talker,a.url,a.ca_file,a.code_file)
        elif a.command == 'init':
            result = collector.initialize(a.reader, a.account, a.page_size, a.max_pending_bytes)
        elif a.command == 'enable':
            result = collector.enable(a.talker)
        elif a.command in {'pending','deferred'}:
            result = getattr(collector,a.command)(a.after, a.limit)
        elif a.command == 'collect':
            result = collector.collect(a.defer_unsupported, a.talker, text_only=a.text_only)
        elif a.command == 'connect':
            result = Uploader(collector).connect(a.credentials_file, a.url, a.ca_file)
        elif a.command in {'upload', 'retained', 'prune'}:
            result = getattr(Uploader(collector), a.command)()
        else:
            result = getattr(collector, a.command)()
        print(json.dumps(result, ensure_ascii=False))
        return int((a.command == 'collect' and any(row['error_code'] for row in result['streams']))
                   or (a.command == 'upload' and bool(result['errors'])))
    except (CollectionError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, EOFError) as exc:
        code = exc.code if isinstance(exc, CollectionError) else 'local_state_error'
        # Reader stdout/stderr may contain private content; only emit our own errors.
        message = str(exc) if isinstance(exc, CollectionError) else '本地状态无法初始化或读写；请检查独立目录、权限和磁盘空间'
        print(json.dumps(dict(ok=False, error=dict(code=code, message=message)), ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
