#!/usr/bin/env python3
"""Agent worker: mirror one WeChat chat into one Feishu group.

The worker is intentionally driven by the read-only rion-wechat-cli tail
stream and the separately configured wechat-mirror lark-cli profile.
"""
from __future__ import annotations

import argparse
import atexit
import base64
import html
import hashlib
import json
import os
import re
import selectors
import signal
import shutil
import subprocess
import sys
import threading
import time
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image
from integrations import readerd_client as rpc, media_stage
from integrations.video_media import is_video
from w2f_protocol.text import split_text, attributed_text

if sys.platform == 'win32':
    import msvcrt

    def _lock_exclusive(handle, blocking: bool) -> None:
        """Whole-file advisory lock; blocking waits indefinitely like flock."""
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not blocking:
                    raise
                time.sleep(0.1)

    def _unlock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_exclusive(handle, blocking: bool) -> None:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))

    def _unlock(handle) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)

try:
    from .storage import MirrorStore
    from .paths import DATA_DIR, DEFAULT_CONFIG, runtime_paths
except ImportError:
    from storage import MirrorStore
    from paths import DATA_DIR, DEFAULT_CONFIG, runtime_paths


ROOT = Path(__file__).resolve().parents[1]
WECHAT_READER = Path(os.environ.get("WECHAT_READER", str(Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "skills/wechat-cli/scripts/reader.sh")))
STICKER_MAX_PX = 200
STICKER_MAX_BYTES = 15 * 1024 * 1024
STICKER_DIR = DATA_DIR / "stickers"
MEDIA_DIR = DATA_DIR / "media"


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default.copy()
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class CliError(RuntimeError):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


class DeliveryUncertain(RuntimeError):
    pass


class ControlChanged(RuntimeError):
    pass


def require_video(path, *, staged=False):
    """Only the producer of a private staging path may remove invalid bytes."""
    if not is_video(path):
        if staged:
            cleanup_staged(path)
            cleanup_staged(Path(path).with_suffix('.cover.jpg'))
        raise CliError('resource_invalid: 视频文件格式或内容无效', uncertain=False)


def safe_error(exc):
    text = str(exc)
    text = re.sub(r'https?://[^\s"<>]+', '[链接已隐藏]', text)
    text = re.sub(r'(?i)(aeskey|app.?secret|access.?token|refresh.?token)[\s:=\"\']+[^\s,<>]+', r'\1=[已隐藏]', text)
    return text[:600]


def run_lark(config: dict[str, Any], args: list[str]) -> dict[str, Any]:
    # CLI local file flags require paths beneath cwd. Keep cwd in local data,
    # never copy private media back into the source checkout.
    arguments = list(args)
    cwd = Path(config.get('data_dir', DATA_DIR)).expanduser().resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    files = []
    for i, argument in enumerate(arguments[:-1]):
        if argument in {'--image','--file','--audio','--video','--video-cover'}:
            value = Path(arguments[i+1])
            if argument == '--video' and (not i or arguments[i-1] != '--text'):
                require_video(cwd / value)
            if value.is_absolute():
                files.append((i+1, value.resolve()))
    if files:
        cwd = Path(os.path.commonpath([str(value.parent) for _, value in files]))
        for i, value in files:
            arguments[i] = str(value.relative_to(cwd))
    lark = shutil.which('lark-cli') or str(Path.home()/'.local/bin/lark-cli')
    cmd = [lark,'--profile',config['lark_profile'],'im',*arguments,'--as','bot','--format','json']
    try:
        proc = subprocess.run(cmd, cwd=cwd, text=True, encoding="utf-8", capture_output=True, timeout=180,
                              env={**os.environ,'LARKSUITE_CLI_NO_UPDATE_NOTIFIER':'1','LARKSUITE_CLI_NO_SKILLS_NOTIFIER':'1'})
    except subprocess.TimeoutExpired:
        raise CliError('飞书响应超时，发送结果待确认', uncertain=True) from None
    if proc.returncode:
        try:
            error = json.loads(proc.stderr).get('error', {})
        except ValueError:
            error = {}
        # A structured API rejection proves the operation was rejected. A
        # transport/process failure does not prove it was never accepted.
        raise CliError(safe_error(error.get('message') or '飞书 CLI 失败'), uncertain=not bool(error.get('code') or error.get('type') in {'validation','confirmation_required'}))
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        raise CliError('飞书返回了不可识别的响应', uncertain=True) from None
    if result.get('ok') is False:
        raise CliError(safe_error(result.get('error')))
    return result


def notify_confirmation(config: dict[str, Any], store: MirrorStore, source_account: str, sender_id: str) -> None:
    """Send one private reminder to the configured administrator."""
    user_id = str(config.get("admin_feishu_user_id") or "").strip()
    if not user_id or not sender_id:
        return
    item = store.claim_confirmation_notification(source_account, sender_id)
    if not item:
        return
    groups = store.list_confirmations()
    group_names = ', '.join(sorted({g['wechat_chat_name'] for x in groups if x['source_account']==source_account and x['wechat_sender_id']==sender_id for g in (x.get('groups') or [{'wechat_chat_name':x.get('wechat_chat_name') or ''}])}))
    text = f"微信群镜像待确认：编号 {item['id']}，昵称「{item.get('display_name') or '未知'}」，微信 ID {sender_id}"
    if group_names:
        text += f"，出现于：{group_names}"
    try:
        run_lark({**config, "lark_profile": config.get("admin_profile") or "wechat-mirror"}, ["+messages-send", "--user-id", user_id, "--text", text, "--idempotency-key", f"mirror-confirm-{item['id']}" + (f"-v{item['notification_generation']}" if item.get('notification_generation') else '')])
    except Exception as exc:
        store.finish_confirmation_notification(int(item["id"]), error=safe_error(exc), generation=item.get("notification_generation",0))
        print(f"身份提醒发送失败 confirmation_id={item['id']}: {safe_error(exc)}", file=sys.stderr, flush=True)
    else:
        store.finish_confirmation_notification(int(item["id"]), generation=item.get("notification_generation",0))


def group_event_body(row: dict[str, Any], config: dict[str, Any], store: MirrorStore) -> str:
    raw = str(row.get('text') or row.get('content') or '')
    source = str(config.get('source_account') or 'default')
    profile = str(config.get('lark_profile') or '')

    def member(sender_id, nickname):
        identity = store.resolve_sender(source, sender_id)
        name = str((identity or {}).get('confirmed_name') or nickname or '成员')
        # Raw WeChat IDs must never appear as a substitute for a display name.
        if name == sender_id or name.endswith('@chatroom'):
            name = '成员'
        mention = store.mention_identity(source, sender_id, profile)
        if mention and str(mention['open_id']).startswith('ou_'):
            return f'<at user_id="{mention["open_id"]}">{html.escape(name)}</at>'
        return html.escape(name)

    # macOS may retain the room prefix and the full sysmsgtemplate XML. Role
    # names in link_list, not its ordering or whitespace, identify the members.
    xml_start = raw.find('<sysmsg')
    if xml_start >= 0:
        try:
            from agents.history_cache import xml
            root = xml(raw[xml_start:].strip(), 65536)
        except (ValueError, ET.ParseError):
            return '群成员变更（姓名暂不可用）'
        content = root.find('.//content_template')
        template = content.findtext('template') if content is not None else None
        if not template:
            return '群成员变更（姓名暂不可用）'
        values = {'history': '聊天记录', 'revoke': ''}
        for link in content.findall('./link_list/link'):
            role = link.get('name', '')
            if role == 'revoke' or link.get('hidden') == '1' or link.get('type') == 'link_revoke':
                values[role] = ''
                continue
            # XML entities are already decoded. Escape only the replacement
            # text here, preserving the trusted member mention markup below.
            title = link.find('title')
            label = ''.join(title.itertext()).strip() if title is not None else ''
            if role == 'history' or link.get('type') == 'link_history':
                values[role] = html.escape(label, quote=False) or '聊天记录'
                continue
            members = link.findall('./memberlist/member')
            if members:
                values[role] = '、'.join(member(
                    (item.findtext('username') or '').strip(),
                    (item.findtext('nickname') or '').strip(),
                ) for item in members)
            elif label and link.get('type') != 'link_profile' and role not in {'username', 'names', 'kickoutname'}:
                values[role] = html.escape(label, quote=False)
        # The local reader's "you" is the WeChat account owner, not the bot
        # or the Feishu reader. Do not guess an inviter ID from a display name.
        template = re.sub(r'^你(?=邀请|将)', '本机微信用户', template)
        body = re.sub(r'\$([^$]+)\$', lambda match: values.get(match.group(1), '成员'),
                      html.escape(template, quote=False))
        return body.strip() or '群成员变更（姓名暂不可用）'

    # Compatibility with reader versions that flatten members into ID/name
    # pairs after the invitation/removal template.
    invite = re.search(r'\$username\$.*?邀请.*?\$names\$.*?加入了群聊', raw, re.S)
    removal = re.search(r'\$username\$.*?将.*?\$names\$.*?移出了群聊', raw, re.S)
    marker = invite or removal
    if not marker:
        return '群成员变更（姓名暂不可用）' if ('$username$' in raw or '$names$' in raw) else (raw or '[群成员变更]')
    tokens = raw[marker.end():].strip().split()
    pairs = [(tokens[i], tokens[i + 1]) for i in range(0, len(tokens) - 1, 2)]
    inviter = member(*pairs[0]) if pairs else '成员'
    invited = '、'.join(member(*pair) for pair in pairs[1:]) if len(pairs) > 1 else '成员'
    return f'{inviter} 邀请 {invited} 加入了群聊' if invite else f'{inviter} 将 {invited} 移出了群聊'


def is_group_event(row: dict[str, Any]) -> bool:
    if 'local_type' in row:
        if type(row['local_type']) is not int or row['local_type'] != 10000:
            return False
    raw = str(row.get('text') or row.get('content') or '')
    return (('<sysmsg' in raw and 'sysmsgtemplate' in raw) or '$username$' in raw or '$names$' in raw or
            (str(row.get('sender_wxid') or '').endswith('@chatroom') and
             str(row.get('kind_name') or '').lower() in {'system', 'sys', 'group_event'}))


def clean_body(row: dict[str, Any]) -> str:
    kind = str(row.get("kind_name") or "text")
    raw = str(row.get("text") or row.get("content") or "")
    from integrations.file_messages import file_share
    file = file_share(row)
    if file:
        return '[文件] ' + (file['name'] or '未命名文件')
    if is_forward_row(row):
        items = forward_items(raw)
        if items:
            return format_forward_items(items)
        return "[转发聊天记录内容暂不可用]"
    if kind in {"sticker", "emoji"}:
        return "[表情]"
    if kind == "channel_video":
        return channel_video_body(raw)
    if kind in {"image", "video", "file", "voice", "audio", "media"}:
        labels = {"image": "图片", "video": "视频", "file": "文件", "voice": "语音", "audio": "语音", "media": "媒体"}
        return f"[{labels.get(kind, '媒体')}]"
    from integrations.article_shares import article_share, article_body
    article = article_share(row)
    if article is not None:
        return article_body(article)
    if raw.startswith("<"):
        # Keep useful fields from app messages while never forwarding raw XML.
        title = re.search(r"<title>(.*?)</title>", raw, re.S)
        urls = re.findall(r"https?://[^\s<>\"']+", raw)
        pieces = []
        if title:
            pieces.append(re.sub(r"\s+", " ", title.group(1)).strip())
        if urls:
            pieces.extend(urls[:3])
        if pieces:
            return "\n".join(dict.fromkeys(pieces))
        return "[富文本消息]"
    from integrations.article_shares import normalize_pasted_article_url
    return normalize_pasted_article_url(raw) or "[空消息]"


def _channel_page_from_ids(object_id: str, nonce: str) -> str:
    """Encode the uint64 IDs, never the full nonce context, as page parameters.

    Reference: wx_channels_download at 124f044235bc706fe796c043a14ff442a150ae5d,
    BuildJumpURLFromParts / EncodeUint64ToBase64. This is not an official
    playback contract; a correctly encoded URL may still be inaccessible.
    """
    parts = nonce.split('_')
    if len(parts) not in {1, 5, 7}:
        return ''
    numeric = parts[:-1] if len(parts) == 7 else parts
    if any(not re.fullmatch(r'[0-9]{1,20}', part) for part in [object_id, *numeric]):
        return ''
    if len(parts) == 7 and not re.fullmatch(
        r'(?:[0-9a-fA-F]{8,64}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})', parts[-1]
    ):
        return ''
    identifiers = [int(object_id), int(parts[0])]
    if any(value >= 1 << 64 for value in identifiers):
        return ''
    oid, nid = [base64.urlsafe_b64encode(value.to_bytes(8, 'big')).decode('ascii').rstrip('=')
                for value in identifiers]
    return f'https://channels.weixin.qq.com/web/pages/feed?oid={oid}&nid={nid}'


def _channel_share_url(value: str) -> str:
    """Accept sharing pages, not media resources or URLs resembling their host."""
    value = value.strip()
    if (not value or any(c.isspace() or ord(c) < 32 or c in '\\<>"\'\x7f' for c in value)
            or re.search(r'%(?![0-9a-fA-F]{2})', value)):
        return ''
    try:
        page = urllib.parse.urlsplit(value)
        if (page.scheme not in {'http', 'https'} or page.username is not None
                or page.password is not None or page.port not in {None, 443 if page.scheme == 'https' else 80}):
            return ''
        query = urllib.parse.parse_qs(page.query, keep_blank_values=True)
        private_keys = {'encfilekey', 'token', 'urltoken', 'aeskey', 'authkey', 'auth_key',
                        'access_token', 'refresh_token', 'signature'}
        private_parameter = r'(?:^|[?&#;=/])(?:' + '|'.join(sorted(private_keys)) + r')='
        for component in (page.query, page.fragment):
            # Inspect encoded/nested values as well as top-level keys. Only use
            # decoded copies for screening; the accepted URL stays byte-for-byte
            # unchanged. Reject embedded resource URLs and excessive nesting.
            for _ in range(4):
                if (re.search(private_parameter, component, re.I)
                        or re.search(r'(?:https?:)?[/\\]{2}', component, re.I)):
                    return ''
                decoded = urllib.parse.unquote(component)
                if decoded == component:
                    break
                component = decoded
            else:
                return ''
        if page.hostname == 'weixin.qq.com' and re.fullmatch(r'/sph/[A-Za-z0-9_-]+/?', page.path):
            return value
        if page.hostname != 'channels.weixin.qq.com':
            return ''
        if page.path == '/finder-preview/pages/sph':
            ids = query.get('id', [])
            return value if len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9_-]+', ids[0]) else ''
        if page.path == '/web/pages/feed':
            if 'oid' not in query and 'nid' not in query:
                # Native shares can already carry an opaque encrypted ID.
                ids = query.get('eid', [])
                return value if len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9_=-]+', ids[0]) else ''
            for key in ('oid', 'nid'):
                ids = query.get(key, [])
                if len(ids) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{11}', ids[0]):
                    return ''
                binary = base64.urlsafe_b64decode(ids[0] + '=')
                if base64.urlsafe_b64encode(binary).decode('ascii').rstrip('=') != ids[0]:
                    return ''
            return value
    except ValueError:
        pass
    return ''


def channel_video_body(raw: str) -> str:
    """Render a Channels share, preferring the original sharing page.

    Type-51 XML contains several signed CDN URLs (video, thumbnail, avatar),
    often mixed with an upgrade/help URL. Those URLs expire and must not be
    forwarded. Internal IDs must be encoded before use as page parameters.
    URL syntax and encoding alone do not establish whether a video can play.
    """
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        root = None
    # XML already unwraps CDATA and decodes entities. Do not scan raw XML or
    # decode URL values a second time, which changes query parameter semantics.
    app = root if root is None or root.tag == 'appmsg' else root.find('appmsg')
    if app is None:
        app = root
    feed = None if app is None else app if app.tag == 'finderFeed' else app.find('finderFeed')
    def text(node, tag):
        return (node.findtext(tag) or '').strip() if node is not None else ''

    share = ''
    for node, tag in ((app, 'url'), (feed, 'url'), (feed, 'shareUrl')):
        share = _channel_share_url(text(node, tag))
        if share:
            break
    url = share or _channel_page_from_ids(text(feed, 'objectId'), text(feed, 'objectNonceId'))
    desc = text(feed, 'desc')
    title = text(app, 'title')
    # Old clients use an upgrade notice as title while the real description is
    # still present in finderFeed.
    if not desc or "升级" in desc or "版本不支持" in desc:
        desc = ""
    if not desc and title and "升级" not in title and "版本不支持" not in title:
        desc = title
    creator = text(feed, 'nickname')
    lines = ["视频号" + (f"：{desc}" if desc else "")]
    if creator:
        lines.append(f"作者：{creator}")
    if url:
        lines.append(url)
    else:
        lines.append("[视频号链接暂不可用，待人工排查]")
    return "\n".join(lines)


def is_forward_row(row: dict[str, Any]) -> bool:
    kind = str(row.get("kind_name") or row.get("kind") or "").lower()
    raw = str(row.get("text") or row.get("content") or "").lower()
    return kind in {"forward", "forward_chat", "merged_forward", "chat_history", "history"} or "<recorditem" in raw or "<datalist" in raw or "<type>19</type>" in raw


def _xml_text(node: ET.Element | None, *tags: str) -> str:
    if node is None:
        return ""
    for tag in tags:
        value = node.findtext(f".//{tag}")
        if value and value.strip():
            return html.unescape(value).strip()
    return ""


def forward_items(raw: str, depth: int = 0) -> list[dict[str, Any]]:
    from integrations.forward_records import parse_record
    return parse_record(raw, depth)


def format_forward_items(items: list[dict[str, Any]], indent: str = "") -> str:
    return "\n".join(f"{indent}{item.get('sender') or '未知发言人'}：{item.get('body') or '[原消息内容不可用]'}" for item in items)


def quote_info(row: dict[str, Any]) -> dict[str, str] | None:
    """Extract the stable parent message reference from WeChat type-57 XML."""
    raw = str(row.get("text") or row.get("content") or "").strip()
    if "<refermsg" not in raw:
        return None
    try:
        root = ET.fromstring(raw)
        parent = root.find(".//refermsg")
        if parent is None:
            return None
        value = lambda tag: str(parent.findtext(tag) or "").strip()
        sender = value("displayname") or "未知发言人"
        content = value("content")
        parent_id = value("svrid")
        source = value("fromusr") or str(row.get("talker") or "")
        if content.startswith("<"):
            try:
                nested = ET.fromstring(html.unescape(content))
                content = (nested.findtext(".//title") or nested.findtext(".//des") or "[媒体或富文本]").strip()
            except ET.ParseError:
                content = "[媒体或富文本]"
        return {"key": f"{source}:{parent_id}" if parent_id else "", "sender": sender, "content": content or "[原消息内容不可用]", "server_id": parent_id}
    except ET.ParseError:
        return None


def sticker_metadata(row: dict[str, Any]) -> dict[str, str]:
    # Some readers expose a display placeholder in text and the XML in content.
    for field in ('content', 'text'):
        raw = str(row.get(field) or '')
        start = raw.find('<')
        if start < 0:
            continue
        try:
            root = ET.fromstring(raw[start:])
            node = root if root.tag == 'emoji' else root.find('.//emoji')
            if node is not None:
                return {k.lower(): v for k, v in node.attrib.items()}
        except ET.ParseError:
            continue
    # WDA 适配层把摘要放在结构化字段里（content 只是 "[表情]" 占位文本）。
    digest = str(row.get('emoji_md5') or '').strip().lower()
    if re.fullmatch(r'[0-9a-f]{32}', digest):
        return {'md5': digest}
    return {}


def sticker_sources(row: dict[str, Any]) -> list[tuple[str, str]]:
    info = sticker_metadata(row)
    candidates = []
    for field in ('cdnurl', 'externurl'):
        url = info.get(field, '')
        if url.startswith(('http://', 'https://')):
            digest = info.get('externmd5') if field == 'externurl' else info.get('md5')
            candidates.append((url, str(digest or info.get('md5') or '').lower()))
    return list(dict.fromkeys(candidates))


def sticker_url(row: dict[str, Any]) -> str | None:
    sources = sticker_sources(row)
    return sources[0][0] if sources else None


def historical_sticker_sources(row: dict[str, Any]) -> list[tuple[str, str]]:
    """Recover URLs for precisely the same sticker in this group, bounded to 100 hits."""
    digest = sticker_metadata(row).get('md5', '').lower()
    talker = str(row.get('talker') or '')
    if not talker or not re.fullmatch(r'[0-9a-f]{32}', digest):
        return []
    try:
        proc = subprocess.run([str(WECHAT_READER), 'search', digest, '--talker', talker,
                               '--limit', '100', '--include-text', '--max-text-chars', '16384'],
                              cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=45)
        if proc.returncode:
            raise CliError('sticker_lookup_failed: 读取器未能查询原始表情记录')
        value = json.loads(proc.stdout)
        if value.get('ok') is False:
            raise CliError('sticker_lookup_failed: 读取器未能查询原始表情记录')
        found = []
        for candidate in value.get('data', value).get('messages', []):
            if str(candidate.get('talker') or '') != talker:
                continue
            if sticker_metadata(candidate).get('md5', '').lower() != digest:
                continue
            found.extend(sticker_sources(candidate))
        return list(dict.fromkeys(found))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise CliError('sticker_lookup_failed: 原始表情记录查询失败或超时') from None


def media_url(row: dict[str, Any], kind: str | None = None) -> str | None:
    """Extract a downloadable URL from common WeChat XML media fields.

    图片消息的缩略图在 cdnurl，大图在 cdnbigimgurl / cdnmidimgurl（#2）；
    仅图片 kind 时优先取大图字段。
    """
    raw = str(row.get("text") or row.get("content") or "")
    fields = ("cdnurl", "url", "videourl", "voiceurl", "fileurl", "externurl")
    if kind == "image":
        fields = ("cdnbigimgurl", "cdnmidimgurl") + fields
    for field in fields:
        match = re.search(rf'{re.escape(field)}\s*=\s*["\']([^"\']+)', raw, re.I)
        if match:
            return html.unescape(match.group(1))
    return None


def reader_media_result(row: dict[str, Any], *, preview_only: bool = False, force_image_lookup: bool = False) -> tuple[list[Path], bool]:
    """Ask the read-only reader for local resources belonging to one message.

    Returns (paths, thumbnail_only); the optional contract field
    "thumbnail_only" marks a degraded image the reader could only find at
    preview quality, so the sender can flag it on the mirrored message.
    """
    talker = str(row.get("talker") or "")
    local_id = str(row.get("local_id") or "")
    if not talker or not local_id:
        return [], False
    # Rion uses a boolean flag. Its positional chat argument silently accepts
    # a trailing "true", which makes the lookup return an empty resource list.
    cmd = [str(row.get("_reader") or WECHAT_READER), "media", "--talker", talker, "--local-id", local_id, "--include-local-paths"]
    if row.get('_wda_file') or row.get('_wda_video'):
        cmd.append("true")
    if row.get('_wda_video') and row.get('_video_recheck'):
        cmd.append("--local-only")
    server_id = str(row.get("server_id") or "")
    if server_id:
        cmd.extend(["--server-id", server_id])
    def lookup_timeout(command):
        remaining = row.get('_video_lookup_deadline', row.get('_file_lookup_deadline',
                            row.get('_image_lookup_deadline', float('inf')))) - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        return min(45, remaining)
    kind = row.get('kind_name')
    direct = None
    if kind in ('image', 'voice', 'audio'):
        direct = rpc.lookup(cmd[0], row, 'voice' if kind == 'audio' else kind, timeout=lookup_timeout(cmd))
    if direct is not None:
        payload = direct
        if kind in ('voice', 'audio'):
            row['_voice'] = direct
    else:
        try:
            proc = subprocess.run(cmd, cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=lookup_timeout(cmd))
            if (not row.get('_wda_file') and not row.get('_wda_video') and proc.returncode == 2
                    and "--include-local-paths" in proc.stderr and "expected one argument" in proc.stderr):
                # Older WDA adapters require the explicit value. Keep deployed
                # Windows readers working until they are updated.
                legacy = list(cmd)
                legacy.insert(legacy.index("--include-local-paths") + 1, "true")
                proc = subprocess.run(legacy, cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=lookup_timeout(legacy))
            if proc.returncode:
                return [], False
            payload = json.loads(proc.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return [], False
    data = payload.get('data', payload)
    resources = list(data.get('resources', []))
    if kind == 'video':
        # Older readerd versions expose video only through the paired media
        # CLI. Return raw candidates for authorization before any file access.
        if data.get('missing') or any(str(data[k]) != str(row.get(k) or 0)
                                      for k in ('talker', 'local_id', 'server_id', 'create_time') if k in data):
            return [], False
        if row.get('resource_roots') is None:
            row['resource_roots'] = data.get('resource_roots')
        sizes = row['_video_sizes'] = {}
        for resource in resources:
            if resource.get('thumbnail_only') or resource.get('thumbnail'):
                continue
            for value in [*(resource.get('local_paths') or []), resource.get('local_path')]:
                if isinstance(value, str) and value:
                    sizes.setdefault(Path(value), []).extend([resource.get('size'), resource.get('length')])
        return list(sizes), False
    available = [r for r in resources if any(Path(p).expanduser().is_file() for p in
                 [*(r.get('local_paths') or []), *([r['local_path']] if r.get('local_path') else [])])]
    if (direct is None and row.get('kind_name') == 'image' and row.get('create_time') and
        (force_image_lookup or not any(not r.get('thumbnail_only') for r in available)
         or (preview_only and not any(r.get('thumbnail_only') for r in available)))):
        command = [str(WECHAT_READER), 'image-resource', '--talker', talker,
                   '--local-id', local_id, '--server-id', str(row.get('server_id') or 0),
                   '--create-time', str(row['create_time'])]
        try:
            result = subprocess.run(command, cwd=ROOT, text=True, encoding='utf-8', capture_output=True, timeout=lookup_timeout(command))
            if result.returncode == 0:
                extra = json.loads(result.stdout).get('data', {})
                if (extra.get('contract') == 'image_resource_v1' and extra.get('talker') == talker
                    and int(extra.get('local_id', -1)) == int(local_id)
                    and int(extra.get('server_id', -1)) == int(row.get('server_id') or 0)
                    and int(extra.get('create_time', -1)) == int(row['create_time'])):
                    resources.extend(extra.get('resources', []))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    originals, previews = [], []
    for resource in resources:
        candidates = previews if resource.get('thumbnail_only') else originals
        paths = list(resource.get('local_paths') or [])
        if resource.get('local_path'):
            paths.append(resource['local_path'])
        for value in paths:
            path = Path(value).expanduser()
            if path.is_file():
                candidates.append(path)
    # Explicit quality is stronger evidence than compressed file size. Do not
    # label an original degraded merely because a preview also exists.
    if preview_only:
        return list(dict.fromkeys(previews)), bool(previews)
    return list(dict.fromkeys(originals or previews)), bool(previews and not originals)


def reader_media_paths(row: dict[str, Any]) -> list[Path]:
    """Local reader resources for one message (see reader_media_result)."""
    return reader_media_result(row)[0]


def wechat_cache_paths(row: dict[str, Any]) -> list[Path]:
    """Find already-cached WeChat media without treating CDN tickets as URLs.

    The cache layout differs between WeChat releases, so callers may provide
    ``wechat_cache_dirs`` or ``WECHAT_CACHE_DIRS``.  Matching requires the
    stable local/server message identifier and never searches by a bare
    filename from an unrelated group.
    """
    roots = row.get("wechat_cache_dirs") or os.environ.get("WECHAT_CACHE_DIRS", "")
    if isinstance(roots, str):
        roots = [item for item in roots.split(os.pathsep) if item]
    local_id = str(row.get("local_id") or "")
    server_id = str(row.get("server_id") or "")
    if not roots or not (local_id or server_id):
        return []
    identifiers = tuple(value for value in (local_id, server_id) if value)
    found: list[Path] = []
    for root_value in roots:
        root = Path(root_value).expanduser()
        if not root.is_dir():
            continue
        try:
            for path in root.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".dat", ".mp4"}:
                    continue
                if not any((re.search(rf"(?<!\d){re.escape(identifier)}(?!\d)", path.stem) if identifier.isdigit() else identifier in path.name) for identifier in identifiers):
                    continue
                found.append(path)
        except OSError:
            continue
    found = list(dict.fromkeys(found))
    talker = str(row.get("talker") or row.get("wechat_talker") or "")
    if talker and len(found) > 1:
        # Current desktop WeChat uses an MD5(talker) directory. Prefer that
        # namespace when present, while keeping flat fixture/cache layouts
        # usable for older clients.
        talker_hash = hashlib.md5(talker.encode()).hexdigest()
        scoped = [path for path in found if talker_hash in str(path)]
        if scoped:
            found = scoped
    return found


def media_doctor(row: dict[str, Any]) -> dict[str, Any]:
    """Report actual media availability; configuration flags alone are not enough."""
    reader_paths = reader_media_paths(row)
    cache_paths = wechat_cache_paths(row)
    return {
        "reader_configured": bool(WECHAT_READER),
        "reader_paths": [str(path) for path in reader_paths],
        "cache_paths": [str(path) for path in cache_paths],
        "available": bool(reader_paths or cache_paths),
        "status": "available" if reader_paths or cache_paths else "resource_missing",
    }


def stage_voice_resource(row, media_dir, namespace):
    """Fallback for Rion versions exposing voice BLOBs outside hardlink.db."""
    import base64
    talker = str(row.get('talker') or '')
    if not talker or not row.get('create_time'):
        return None
    args = [str(WECHAT_READER),'voice-resource','--talker',talker,
            '--local-id',str(int(row.get('local_id') or 0)),
            '--server-id',str(int(row.get('server_id') or 0)),
            '--create-time',str(int(row['create_time']))]
    try:
        value = row.pop('_voice', None)
        if value is None:
            value = rpc.lookup(args[0], row, 'voice')
        if value is None:
            result = subprocess.run(args,cwd=ROOT,capture_output=True,text=True,encoding='utf-8',timeout=45)
            if result.returncode:
                return None
            value = json.loads(result.stdout).get('data',{})
        if value.get('contract')!='voice_resource_v1' or value.get('talker')!=talker or int(value.get('local_id',-1))!=int(row['local_id']):
            return None
        if value.get('extension') not in {'.silk','.amr'} or len(value.get('base64',''))>24*1024*1024:
            return None
        data = base64.b64decode(value['base64'],validate=True)
        if not data.startswith((b'\x02#!SILK_V3',b'#!SILK_V3',b'#!AMR')):
            return None
        media_dir.mkdir(parents=True,exist_ok=True)
        path = media_dir / f"{namespace}-{int(row['local_id'])}{value['extension']}"
        media_stage.decoded(path, data)
        return str(path)
    except (OSError,ValueError,subprocess.TimeoutExpired):
        return None


def stage_media(row: dict[str, Any], kind: str) -> tuple[str | None, bool]:
    """Prefer explicit originals; stage a preview if all originals are unusable.

    Size only orders candidates of the same quality. Preview resources are
    queried again on staging failure so normal delivery needs one reader call.
    Upload/permission failures do not silently downgrade the selected image.
    """
    if kind == 'video':
        from agents.video_messages import stage
        return stage(sys.modules[__name__], row), False
    if kind == 'file':
        from integrations.file_messages import file_share
        if file_share(row):
            from agents.file_messages import stage_file
            return stage_file(sys.modules[__name__], row)
    original_deadline = row.get('_image_lookup_deadline') if kind == 'image' else None
    if kind in ('voice', 'audio') and rpc.native(WECHAT_READER):
        value = rpc.lookup(WECHAT_READER, row, 'voice')
        if value is not None:
            media_dir = Path(row.get('media_dir') or MEDIA_DIR)
            return stage_voice_resource(dict(row, _voice=value), media_dir, str(row.get('binding_id', 1))), False
    local_candidates, thumbnail_only = reader_media_result(row)
    if kind == 'image' and row.get('_wxcdn_candidate') is True:
        # Evidence must come from this reader lookup, never a message field.
        row['_wxcdn_thumbnail'] = (local_candidates[0] if thumbnail_only
            and len(local_candidates) == 1 and local_candidates[0].name.endswith('_t.dat') else None)
    # Grace checks already have a validated preview. Only consider explicit
    # originals here; a fresh cache scan or URL download extends that wait.
    if original_deadline is not None and (time.monotonic() >= original_deadline
                                          or thumbnail_only or not local_candidates):
        return None, True
    if not local_candidates:
        local_candidates = wechat_cache_paths(row)
    media_dir = Path(os.environ.get("W2F_MEDIA_DIR", os.environ.get("CHZ_MEDIA_DIR", str(row.get("media_dir") or MEDIA_DIR)))).expanduser()
    namespace = str(row.get("binding_id",1)) + "-" + hashlib.sha1(str(row.get("talker") or "default").encode()).hexdigest()[:10]
    local_id = int(row.get("local_id") or 0)
    if not local_candidates and kind in {'voice','audio'}:
        voice = stage_voice_resource(row,media_dir,namespace)
        if voice:
            return voice,False
    last_error = None
    try_previews = bool(local_candidates) and not thumbnail_only and kind == 'image'
    try_attachment_original = try_previews
    attempted_paths = set()
    while local_candidates:
        try:
            local_candidates = sorted(local_candidates, key=lambda item: item.stat().st_size, reverse=True)
        except OSError:
            pass
        for source_path in local_candidates:
            if original_deadline is not None and time.monotonic() >= original_deadline:
                return None, True
            attempted_paths.add(source_path)
            try:
                if source_path.stat().st_size == 0:
                    raise CliError('decode_failed: 本机媒体资源为空')
                media_dir.mkdir(parents=True, exist_ok=True)
                suffix = source_path.suffix.lower() or {"image": ".jpg", "video": ".mp4", "voice": ".ogg", "file": ".bin"}.get(kind, ".bin")
                path = media_dir / f"{namespace}-{local_id}{suffix}"
                if kind == "image" and suffix == ".dat":
                    if not decode_wechat_dat(source_path, path, allow_macos_derivation=row.get('macos_image_key_derivation') is True):
                        raise CliError('decode_failed: 无法解码本机图片资源')
                    path = next((media_dir / f"{namespace}-{local_id}{ext}" for ext in (".png",".jpg",".gif",".webp") if (media_dir / f"{namespace}-{local_id}{ext}").is_file()), path)
                else:
                    media_stage.copy(source_path, path)
                if thumbnail_only:
                    row['_image_quality_reason'] = str(last_error).split(':', 1)[0] if last_error else 'original_unavailable'
                return str(path), thumbnail_only
            except CliError as exc:
                last_error = exc
            except OSError as exc:
                last_error = CliError('resource_missing: 本地媒体暂存失败 ' + type(exc).__name__)
        if try_attachment_original:
            try_attachment_original = False
            expanded, preview = reader_media_result(row, force_image_lookup=True)
            remaining = [p for p in expanded if p not in attempted_paths] if not preview else []
            if remaining:
                local_candidates = remaining
                continue
        if try_previews and original_deadline is None:
            local_candidates, thumbnail_only = reader_media_result(row, preview_only=True)
            try_previews = False
        else:
            break
    if original_deadline is not None:
        return None, True
    # Ordinary macOS image XML contains opaque CDN tickets. Never interpret
    # a message-supplied ticket (even a URL-shaped one) as a destination.
    url = None if (sys.platform == 'darwin' and kind == 'image'
                   and row.get('local_type') == 3) else media_url(row, kind=kind)
    if not url or not url.startswith(("http://", "https://")):
        if last_error:
            raise last_error
        return None, thumbnail_only
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "wechat-feishu-mirror/1.0"})
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = response.read(100 * 1024 * 1024 + 1)
            content_type = str(response.headers.get("Content-Type") or "").split(";", 1)[0].lower()
        if len(payload) > 100 * 1024 * 1024:
            raise CliError('resource_too_large: 媒体下载超过 100 MB，等待人工处理')
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "video/mp4": ".mp4", "audio/ogg": ".ogg"}.get(content_type)
        if not ext:
            ext = {"image": ".jpg", "video": ".mp4", "file": ".bin", "voice": ".ogg"}.get(kind, ".bin")
        media_dir.mkdir(parents=True, exist_ok=True)
        path = media_dir / f"{namespace}-{local_id}{ext}"
        path.write_bytes(payload)
        return str(path), thumbnail_only
    except Exception as exc:
        if isinstance(exc,CliError):raise
        raise CliError('download_failed: 媒体下载失败 '+type(exc).__name__) from None


def normalize_sticker(payload: bytes, row: dict[str, Any]) -> str:
    if len(payload) > STICKER_MAX_BYTES:
        raise CliError('resource_too_large: 表情超过 15 MB')
    try:
        with Image.open(BytesIO(payload)) as source:
            frames, durations = [], []
            frame_count = getattr(source, 'n_frames', 1)
            if frame_count > 500 or source.width * source.height * frame_count > 100_000_000:
                raise CliError('resource_too_large: 表情帧数或解码尺寸过大')
            loop = int(source.info.get('loop', 0) or 0)
            for index in range(frame_count):
                source.seek(index)
                frame = source.convert('RGBA')
                frame.thumbnail((STICKER_MAX_PX, STICKER_MAX_PX), Image.Resampling.LANCZOS)
                frames.append(frame.copy())
                durations.append(int(source.info.get('duration', 100) or 100))
        namespace = str(row.get('binding_id', 1)) + '-' + hashlib.sha1(str(row.get('talker') or 'default').encode()).hexdigest()[:10]
        directory = Path(row.get('media_dir') or STICKER_DIR) / 'stickers'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{namespace}-{int(row.get('local_id') or 0)}.{('gif' if len(frames) > 1 else 'png')}"
        if len(frames) > 1:
            frames[0].save(path, format='GIF', save_all=True, append_images=frames[1:],
                           duration=durations, loop=loop, disposal=2, optimize=False)
        else:
            frames[0].save(path, format='PNG', optimize=True)
        return str(path)
    except (OSError, ValueError, Image.DecompressionBombError):
        raise CliError('sticker_decode_failed: 表情资源不能解码为图片') from None


def stage_sticker(row: dict[str, Any]) -> str | None:
    """Try message URLs/local resources, then recover the same digest from history."""
    tried = set()
    errors = []

    def download(candidates):
        for url, digest in candidates:
            if url in tried:
                continue
            tried.add(url)
            try:
                request = urllib.request.Request(url, headers={'User-Agent': 'wechat-feishu-mirror/1.0'})
                with urllib.request.urlopen(request, timeout=15) as response:
                    payload = response.read(STICKER_MAX_BYTES + 1)
                if len(payload) > STICKER_MAX_BYTES:
                    raise CliError('resource_too_large: 表情超过 15 MB')
                if re.fullmatch(r'[0-9a-f]{32}', digest) and hashlib.md5(payload).hexdigest() != digest:
                    raise CliError('sticker_digest_mismatch: 下载内容与原表情摘要不一致')
                return normalize_sticker(payload, row)
            except CliError as exc:
                errors.append(exc)
            except Exception:
                errors.append(CliError('sticker_download_failed: 表情下载失败'))
        return None

    staged = download(sticker_sources(row))
    if staged:
        return staged
    digest = sticker_metadata(row).get('md5', '').lower()
    for path in reader_media_paths(row):
        try:
            if path.stat().st_size > STICKER_MAX_BYTES:
                continue
            payload = path.read_bytes()
            if re.fullmatch(r'[0-9a-f]{32}', digest) and hashlib.md5(payload).hexdigest() != digest:
                continue
            return normalize_sticker(payload, row)
        except (OSError, CliError):
            continue
    try:
        staged = download(historical_sticker_sources(row))
        if staged:
            return staged
    except CliError as exc:
        errors.append(exc)
    if errors:
        raise errors[-1]
    raise CliError('sticker_resource_missing: 当前消息及本群历史中未找到可用表情资源')


def ffmpeg_executable() -> str | None:
    """Respect PATH, then macOS package locations for GUI-launched services."""
    encoder = shutil.which('ffmpeg')
    if not encoder and sys.platform == 'darwin':
        encoder = shutil.which('ffmpeg', path='/opt/homebrew/bin:/usr/local/bin')
    return encoder


def voice_upload_args(path: str) -> tuple[list[str], str | None]:
    """Prefer a playable Feishu voice message; preserve unsupported audio as a file."""
    source = Path(path)
    def private_output(suffix):
        fd,name=tempfile.mkstemp(prefix=source.stem+'-decode-',suffix=suffix,dir=source.parent)
        os.close(fd)
        return Path(name)
    if source.suffix.lower() in {'.opus', '.ogg'}:
        return ['--audio', path], None
    if source.suffix.lower() in {'.silk','.slk'}:
        encoder = ffmpeg_executable()
        if encoder:
            pcm = private_output('.pcm');converted = private_output('.opus')
            try:
                decoded = subprocess.run([sys.executable,'-m','agents.voice_codec',str(source),str(pcm)],
                    cwd=ROOT,capture_output=True,timeout=30)
                if decoded.returncode==0 and pcm.is_file() and pcm.stat().st_size:
                    encoded = subprocess.run([encoder,'-v','error','-y','-f','s16le','-ar','24000','-ac','1',
                        '-i',str(pcm),'-c:a','libopus','-b:a','24k',str(converted)],capture_output=True,timeout=30)
                    if encoded.returncode==0 and converted.is_file() and converted.stat().st_size:
                        return ['--audio',str(converted)],str(converted)
            except (OSError,subprocess.TimeoutExpired):
                pass
            finally:
                cleanup_staged(str(pcm))
            cleanup_staged(str(converted))
    if source.suffix.lower() in {'.amr', '.aac', '.m4a', '.mp3', '.wav'}:
        encoder = ffmpeg_executable()
        if encoder:
            converted = private_output('.opus')
            try:
                result = subprocess.run([encoder, '-v', 'error', '-y', '-i', str(source),
                                         '-vn', '-c:a', 'libopus', '-b:a', '24k', str(converted)],
                                        capture_output=True, timeout=60)
                if result.returncode == 0 and converted.is_file() and converted.stat().st_size:
                    return ['--audio', str(converted)], str(converted)
            except (OSError, subprocess.TimeoutExpired):
                pass
            cleanup_staged(str(converted))
    return ['--file', path], None


def cleanup_staged(path: str | None) -> None:
    if not path:
        return
    try:
        Path(path).expanduser().unlink(missing_ok=True)
    except OSError:
        pass


def decode_wechat_dat(source: Path, destination: Path, *, allow_macos_derivation=False) -> bool:
    from agents.media_images import decode_dat, ImageResourceError
    try:
        decoded = decode_dat(source, allow_macos_derivation=allow_macos_derivation)
        with Image.open(BytesIO(decoded)) as image:
            extension = {'JPEG': '.jpg', 'PNG': '.png', 'GIF': '.gif', 'WEBP': '.webp'}.get(image.format)
        if not extension:
            return False
        media_stage.decoded(destination.with_suffix(extension), decoded, source)
        return True
    except ImageResourceError as exc:
        raise CliError(str(exc)) from None
    except OSError:
        return False


def message_key(row: dict[str, Any]) -> str:
    return f"{row.get('talker', '')}:{row.get('local_id', row.get('server_id', ''))}"


def delivery_key(config, key, part):
    scope = f"{config.get('source_account','default')}:{config.get('binding_id',1)}:{config.get('lark_app_id','')}:{config['feishu_chat_id']}:{key}:{part}"
    return 'wx-' + hashlib.sha256(scope.encode()).hexdigest()[:40]


def check_control(config, store):
    if not config.get('_guard'):
        return
    bid = int(config['binding_id'])
    binding = store.get_worker_state(bid)
    if not binding or binding['archived'] or not binding['enabled'] or not binding['profile_enabled'] or binding['control_status'] != 'running':
        raise ControlChanged('绑定已暂停、停止或应用不可用')
    config.update(binding)
    config['lark_profile'] = binding['current_profile_name']


def send_part(config, store, message, part, arguments):
    check_control(config, store)
    history = part.startswith('join-history-') or part == 'history-unavailable'
    key = 'join-history' if part.startswith('join-history-') else message['wechat_message_key']
    record = store.prepare_delivery(message['id'], part, arguments, delivery_key(config, key, part))
    if record['state'] == 'sent':
        return {'data': {'message_id': record['feishu_message_id']}}
    if history and (record['state'] != 'pending' or record['attempted_at'] is not None):
        raise DeliveryUncertain('共享历史发送结果待核对')
    if config.get('_attachment'):
        from agents.media_retry import validate_upload
        if record['state'] != 'pending' or record['attempted_at'] is not None:
            raise DeliveryUncertain('媒体补发回执待核对')
        if json.loads(record['payload_json']) != arguments:
            raise DeliveryUncertain('媒体补发目标或快照已变化')
        validate_upload(sys.modules[__name__], arguments[3:], *config['_attachment'])
    if record['state'] in {'sending','uncertain'} and time.time() - (record['attempted_at'] or 0) > 3500:
        store.set_delivery(message['id'], part, 'uncertain', error='发送回执缺失且已超过飞书去重窗口；请核对飞书消息后确认回执')
        raise DeliveryUncertain('发送回执不确定，已停止后续发送，等待核对')
    arguments = json.loads(record['payload_json'])
    # A retry can reuse a different, older file than the newly staged one.
    video = (part == 'media' and message.get('kind') == 'video') or part.startswith('forward-video-')
    if arguments[3:4] == ['--video'] or (video and arguments[3:4] == ['--file']):
        try:
            require_video(arguments[4])
        except CliError:
            if record['state'] in {'sending', 'uncertain'}:
                raise DeliveryUncertain('视频发送回执不确定，请先核对飞书消息') from None
            raise
    store.set_delivery(message['id'], part, 'sending')
    try:
        result = run_lark(config, [*arguments, '--idempotency-key', record['idempotency_key']])
    except Exception as exc:
        # Retrying a definitive rejection is safe even beyond the remote UUID
        # window. Unknown outcomes must preserve the original attempt time.
        definite = isinstance(exc, CliError) and not exc.uncertain
        if (definite and video and record['state'] in {'sending', 'uncertain'}
                and str(exc).startswith('resource_invalid:')):
            definite = False
        store.set_delivery(message['id'], part, 'pending' if definite else 'uncertain', error='共享历史发送失败' if history else safe_error(exc))
        if definite:
            with store.connect() as db:
                db.execute('UPDATE deliveries SET attempted_at=NULL WHERE message_id=? AND part=?', (message['id'],part))
        raise
    remote_id = str((result.get('data') or {}).get('message_id') or '')
    if not remote_id:
        store.set_delivery(message['id'], part, 'uncertain', error='飞书未返回消息 ID')
        raise DeliveryUncertain('发送回执缺少消息 ID')
    store.set_delivery(message['id'], part, 'sent', remote_id)
    return result


def resolve_name(store, config, sender_id, nickname, unique_key):
    source = str(config.get('source_account','default'))
    identity = store.resolve_sender(source, sender_id) if sender_id else None
    if identity and identity.get('confirmed_name'):
        return identity['confirmed_name'], identity.get('person_id')
    # Without a stable ID, each observation stays separate from namesakes.
    pending = sender_id or 'unidentified:' + unique_key
    store.record_sender(source, pending, nickname, binding_id=int(config.get('binding_id',1)))
    notify_confirmation(config, store, source, pending)
    return nickname or '未知发言人', None




def forward_record_texts(row, config, store):
    items = row.get('forward_items') or forward_items(str(row.get('text') or row.get('content') or ''))
    def render(records, prefix=''):
        lines=[]
        for i,item in enumerate(records):
            from integrations.forward_records import stable_sender_id
            sender_id = stable_sender_id(item.get('sender_id'))
            if sender_id:
                name,_ = resolve_name(store, config, sender_id, item.get('sender',''), f"{message_key(row)}:forward:{prefix}{i}")
            else:
                name = item.get('sender') or '未知发言人'
            lines.append(f"{name}：{item.get('body') or '[转发记录]'}")
            if item.get('children'):
                lines.extend('  '+line for line in render(item['children'], prefix+str(i)+'.'))
        return lines
    return render(items) if items else ['[转发聊天记录内容暂不可用]']


def forward_body(row, config, store):
    return '\n'.join(forward_record_texts(row, config, store))


def retain_legacy_article_cover_failure(store, message):
    # Article previews belong to Feishu's original-link rendering. CLI image
    # URLs can silently fall back to text, so never send a separate cover,
    # including from plans or retry jobs saved by older workers.
    # Keep unresolved historical deliveries visible; skipping the old upload
    # must not turn an uncertain receipt into a reported success.
    with store.connect() as db:
        jobs = db.execute("SELECT id FROM media_jobs WHERE message_id=? AND media_type='article_cover' AND state!='uploaded'", (message['id'],)).fetchall()
        for job in jobs:
            db.execute("UPDATE media_jobs SET state='manual',error=COALESCE(error,'文章独立封面补发已停用；历史发送结果保留待核对'),updated_at=? WHERE id=?", (time.time(), job['id']))
    return bool(jobs)


def send_row(config: dict[str, Any], row: dict[str, Any], state: dict[str, Any], store: MirrorStore) -> None:
    key = message_key(row); bid = int(config.get('binding_id',1))
    kind = str(row.get('kind_name') or 'text')
    from integrations.file_messages import file_share
    from agents import media_retry
    previous = store.message(key, bid)
    if kind in {'app','appmsg','file','type_49'} and file_share(row) and (not previous or not store.setting(f'render:{previous["id"]}')):
        row = {**row, 'kind_name': 'file'}
        kind = 'file'
    store.upsert_message(key,row,kind,binding_id=bid,source_account=str(config.get('source_account','default')))
    message = store.message(key,bid)
    if message['state'] in {'sent','placeholder'} and not config.get('_retry_media'):
        return
    if config.get('_guard') and config.get('_check_profile'):
        from agents.manage import profile_list
        profile_list(store)
    check_control(config,store)
    if row.get('local_type') == 10000:
        from agents.join_history import deliver
        if deliver(sys.modules[__name__], config, store, message):
            return
    # Freeze attribution on the first send attempt so a partially delivered
    # message does not change names when it resumes.
    if str(message.get('idempotency_key') or '').startswith('wx-'):
        name, person = message['sender_name'], message.get('sender_person_id')
    elif is_group_event(row):
        name, person = '群事件', None
    else:
        name,person = resolve_name(store,config,str(row.get('sender_wxid') or ''),str(row.get('sender') or ''),key)
    store.mark_message(key,'processing',binding_id=bid,sender_name=name,sender_person_id=person,idempotency_key=delivery_key(config,key,'message'))
    message = store.message(key,bid)
    send = lambda part,args: send_part(config,store,message,part,args)
    target = ['+messages-send','--chat-id',config['feishu_chat_id']]
    if config.get('_retry_media') and message.get('feishu_message_id'):
        target=['+messages-reply','--message-id',message['feishu_message_id']]
    placeholder = False
    try:
        transcript = str(row.get('voice_transcript') or row.get('voiceTranscript') or '').strip()
        if kind in {'voice','audio'} and transcript:
            result=send('text-0',target+['--text',f'{name}：{transcript}'])
        elif kind == 'video':
            from agents.video_messages import deliver
            result, placeholder = deliver(sys.modules[__name__], config, store, message, row, name, target)
        elif kind in {'sticker','emoji','image','file','voice','audio','media'}:
            # A saved receipt lets an upload survive a crash after the file was
            # deleted, without attempting to download an expired URL again.
            sent_media = store.delivery(message['id'],'media')
            fallback = store.delivery(message['id'],'fallback')
            media_input = None
            if sent_media and sent_media['state']=='sent':
                result = {'data':{'message_id':sent_media['feishu_message_id']}}
            elif fallback and fallback['state']=='sent' and not config.get('_retry_media'):
                result = {'data':{'message_id':fallback['feishu_message_id']}}; placeholder=True
                info = file_share(row, with_type=True) if kind == 'file' else None
                if info and not sent_media and '文件尚未就绪' in fallback['payload_json']:
                    media_retry.register(store, config, message['id'], kind, 'file-attachment',
                                         fallback['feishu_message_id'], '文件尚未就绪', pending=info['app_type']==74)
            else:
                label = {'sticker':'表情','emoji':'表情','image':'图片','file':'文件','voice':'语音','audio':'语音'}.get(kind,'媒体')
                enriched = {**row,'binding_id':bid,'media_dir':config.get('media_dir', str(MEDIA_DIR)),
                            'macos_image_key_derivation':config.get('macos_image_key_derivation') is True}
                try:
                    if kind in {'sticker','emoji'}:
                        media_input,thumbnail_only = stage_sticker(enriched),False
                    elif kind == 'image':
                        from agents.image_original import stage_initial
                        media_input,thumbnail_only = stage_initial(sys.modules[__name__],store,message,enriched,config=config)
                    elif kind == 'file' and file_share(enriched):
                        from agents.file_messages import stage_initial
                        media_input,thumbnail_only = stage_initial(sys.modules[__name__],store,message,
                            {**enriched, '_reader': config.get('wechat_reader'), 'resource_roots': config.get('resource_roots')},
                            config=config)
                    else:
                        media_input,thumbnail_only = stage_media(enriched,kind)
                    if not media_input:
                        raise CliError('resource_missing: 本机未找到可上传资源')
                    if not config.get('_retry_media'):
                        note='（原图未同步，已发送缩略图）' if thumbnail_only else ''
                        send('name',target+['--text',f'{name}：{note}'])
                    if kind == 'image':
                        from agents.image_original import send_quality_notice
                        send_quality_notice(store,message['id'],thumbnail_only,target,send)
                    flag='--image' if kind in {'image','sticker','emoji'} else '--file'
                    media_args = [flag,media_input]
                    converted_voice=None
                    if kind in {'audio','voice'}:
                        media_args,converted_voice=voice_upload_args(media_input)
                    try:
                        if kind == 'file' and (info := file_share(enriched)) and info['md5']:
                            if Path(media_input).is_relative_to(Path(enriched['media_dir']).resolve()):
                                media_retry.validate_upload(sys.modules[__name__], media_args, Path(enriched['media_dir']).resolve(), info)
                        result=send('media',target+media_args)
                    finally:
                        cleanup_staged(converted_voice)
                    store.add_media_job(message['id'],kind,None,media_input,'uploaded')
                    cleanup_staged(media_input)
                except CliError as exc:
                    if exc.uncertain: raise
                    file_info = file_share(enriched, with_type=True) if kind == 'file' else None
                    pending_file = bool(file_info and str(exc).startswith('resource_missing'))
                    body = f'{name}：[文件尚未就绪，等待补发] {file_info["name"]}' if pending_file else f'{name}：[{label}资源不可用，待人工排查]'
                    result=send('fallback',target+['--text',body])
                    if pending_file and not config.get('_retry_media'):
                        media_retry.register(store, config, message['id'], kind, 'file-attachment',
                                             result['data']['message_id'], safe_error(exc), pending=file_info['app_type']==74)
                    elif not pending_file:
                        store.add_media_job(message['id'],kind,None,media_input,'placeholder',safe_error(exc))
                    placeholder=True
            if kind == 'image' and not placeholder:
                from agents.image_original import register_preview
                register_preview(store,message['id'],automatic=config.get('media_auto_retry_enabled',True) is True and config.get('image_original_auto_retry',True) is True)
        else:
            plan_key=f'render:{message["id"]}'
            plan=store.setting(plan_key)
            if not plan:
                records = forward_record_texts(row,config,store) if is_forward_row(row) else None
                body = group_event_body(row,config,store) if is_group_event(row) else ('\n'.join(records) if records else clean_body(row))
                quote=quote_info(row)
                parent=store.find_message_by_server_id(bid,quote['server_id']) if quote and quote.get('server_id') else None
                if quote and parent and parent.get('feishu_message_id'):
                    target=['+messages-reply','--message-id',parent['feishu_message_id']]
                elif quote:
                    raw=str(row.get('text') or row.get('content') or '')
                    try:
                        node=ET.fromstring(raw).find('.//refermsg')
                        sender_id=node.findtext('chatusr') or node.findtext('fromusr') or ''
                        if sender_id.endswith('@chatroom'): sender_id=''
                    except (ET.ParseError,AttributeError): sender_id=''
                    quoted_name,_=resolve_name(store,config,sender_id,quote['sender'],key+':quote')
                    suffix = f"\n> {quoted_name}：{quote['content']}"
                    body += suffix
                    if records:
                        records[-1] += suffix
                if records:
                    from integrations.forward_layout import split_forward_records
                    parts, record_parts = split_forward_records(records, name, with_record_parts=True)
                else:
                    parts = attributed_text(name, body)
                plan={'target':target,'parts':parts,'placeholder':is_forward_row(row) and body=='[转发聊天记录内容暂不可用]'}
                if records:
                    from agents.forward_media import video_plan, image_plan, file_plan
                    plan['videos'] = video_plan(row, records, record_parts)
                    plan['files'] = file_plan(row, records, record_parts)
                    plan['images'] = image_plan(row, records, record_parts)
                from integrations.article_shares import article_share
                if not is_forward_row(row) and not is_group_event(row) and not quote:
                    plan['article'] = article_share(row)
                store.save_setting(plan_key,plan)
            for index,part in enumerate(plan['parts']):
                result=send(f'text-{index}',plan['target']+['--text',part])
                if plan.get('videos') or plan.get('images') or plan.get('files'):
                    from agents.forward_media import deliver_media
                    deliver_media(sys.modules[__name__],config,store,message,row,plan,index)
            cover_missing=retain_legacy_article_cover_failure(store,message)
            from agents.forward_media import has_media_failures
            placeholder=plan['placeholder'] or cover_missing or has_media_failures(store,message['id'])
        store.mark_message(key,'placeholder' if placeholder else 'sent',binding_id=bid,feishu_message_id=message['feishu_message_id'] if config.get('_retry_media') else str(result['data']['message_id']))
    except Exception as exc:
        store.mark_message(key,'failed',binding_id=bid,error=safe_error(exc))
        raise
    print(f'已同步 binding={bid} local_id={row.get("local_id")} kind={kind}',flush=True)


def video_cover(path):
    encoder = ffmpeg_executable()
    if not encoder:
        return None
    cover = path.with_suffix('.cover.jpg')
    try:
        ordinary = path.name.startswith('video-')
        result = subprocess.run([encoder, '-v', 'error', '-n' if ordinary else '-y',
                                 '-protocol_whitelist', 'file', '-i', str(path),
                                 '-frames:v', '1', '-vf', 'scale=640:-2', str(cover)],
                                capture_output=True, timeout=3 if ordinary else 30)
        return cover if result.returncode==0 and cover.exists() else None
    except (OSError,subprocess.TimeoutExpired): return None


def source_page(config, cursor, high=None, after=None):
    args=[str(config.get('wechat_reader') or WECHAT_READER),'sync-page','--talker',config['wechat_talker'],'--after-local-id',str(cursor),'--limit',str(config.get('page_size',100))]
    client = rpc.native(args[0])
    if client:
        params = dict(talker=config['wechat_talker'], after_local_id=cursor,
                      limit=int(config.get('page_size', 100)), through_local_id=high)
        if after:
            params.update(page_after_time=after['time'], page_after_local_id=after['local_id'])
        try:
            return client.page(**params)
        except rpc.Unavailable:
            pass
    if high is not None: args+=['--through-local-id',str(high)]
    if after: args+=['--page-after-time',str(after['time']),'--page-after-local-id',str(after['local_id'])]
    try:
        proc=subprocess.run(args,cwd=ROOT,capture_output=True,text=True,encoding='utf-8',timeout=60)
        value=json.loads(proc.stdout)
    except (OSError,subprocess.TimeoutExpired,ValueError):
        raise RuntimeError('微信读取失败，请检查 CLI 和 sync-page 扩展') from None
    if proc.returncode or value.get('ok') is False:
        detail = value.get('error')
        raise RuntimeError(rpc.safe_code(detail.get('code') if isinstance(detail, dict) else None))
    data=value.get('data',{})
    if data.get('contract')!='ordered_sync_v1':
        raise RuntimeError('读取器缺少完整分页契约，保留游标并停止补发')
    return data


def recover_once(config,store,reader=source_page):
    """Ingest a fixed source interval durably, drain it, then advance cursor.

    Both normal polling and offline recovery use this exact pipeline. No
    sleeps between backlog pages, and no newer snapshot overtakes this one.
    """
    bid=int(config['binding_id']); check_control(config,store)
    state=store.recovery(bid); base=store.get_cursor(bid)
    if not state['initialized']:
        page=reader(config,0)
        store.initialize_cursor(bid,int(page['through_local_id']))
        store.update_recovery(bid,phase='idle',remaining=0,last_scan_at=time.time())
        return 0
    high=state.get('high'); after=state.get('after')
    if not state.get('scan_complete'):
        while True:
            check_control(config,store)
            page=reader(config,base,high,after)
            if page.get('contract')!='ordered_sync_v1': raise RuntimeError('无完整分页契约')
            if high is not None and page['through_local_id'] != high:
                raise RuntimeError('source_gap')
            high=int(page['through_local_id'])
            rows=page['messages']
            if high < base or (page['has_more'] and (not rows or page.get('next')==after)):
                raise RuntimeError('源分页游标没有推进；保留同步位置')
            if (not rows and high == base and not page['has_more'] and state.get('phase') == 'idle'
                    and not state.get('error') and state.get('high') is None and not store.pending_messages(bid)):
                return 0
            previous = (after['time'], after['local_id']) if after else None
            if not rows and high > base and not after:
                raise RuntimeError('source_gap')
            for row in rows:
                key = row['create_time'], row['local_id']
                if previous is not None and key <= previous:
                    raise RuntimeError('source_gap')
                previous = key
                if row.get('talker')!=config['wechat_talker'] or not base < int(row['local_id']) <= high:
                    raise RuntimeError('分页源群或消息范围不匹配')
                existing = store.message(message_key(row), bid)
                if existing and str(existing['server_id']) != str(row.get('server_id') or ''):
                    raise RuntimeError('source_collision')
                store.upsert_message(message_key(row),row,row.get('kind_name','text'),binding_id=bid,source_account=config.get('source_account','default'))
            if page['has_more'] and page.get('next') != dict(time=previous[0], local_id=previous[1]):
                raise RuntimeError('source_gap')
            after=page.get('next') or after
            # Persist pagination only after every row in this page is durable.
            store.update_recovery(bid,phase='scanning',high=high,after=after,scan_complete=not page['has_more'],remaining=len(store.pending_messages(bid)),last_scan_at=time.time(),error=None)
            rpc.captured(config.get('wechat_reader') or WECHAT_READER, rows)
            if not page['has_more']: break
    pending=store.pending_messages(bid)
    store.update_recovery(bid,phase='catching_up' if pending else 'idle',remaining=len(pending))
    delivered=0
    from integrations.forward_records import walk_records
    from agents.file_messages import pending_options
    from integrations.file_messages import file_share
    cli = config.get('wechat_reader') or WECHAT_READER
    for offset in range(0, len(pending), 32):
        batch = [json.loads(item['payload_json']) for item in pending[offset:offset + 32]]
        requests = []
        if rpc.native(cli):
            for row in batch:
                kind = row['kind_name']
                if row.get('local_type') == 10000:
                    continue
                if kind in ('file', 'app', 'appmsg', 'text') and row.get('create_time') is not None and file_share(row):
                    requests.append(rpc.descriptor(row, 'file', **pending_options(row)))
                elif kind in ('image', 'voice') and row.get('create_time') is not None:
                    requests.append(rpc.descriptor(row, kind))
                elif kind == 'forward_chat':
                    requests.extend(rpc.descriptor(row, 'forward', item_path=path, indexed_only=True)
                                    for path, part in walk_records(row.get('forward_items') or [])
                                    if part.get('kind') in ('image', 'video', 'file'))
        with rpc.prefetch(cli, requests):
            for row in batch:
                check_control(config,store)
                send_row(config,row,{},store)
                delivered+=1
                store.update_recovery(bid,phase='catching_up',remaining=len(pending)-delivered,last_delivery_at=time.time())
    # No cursor can jump over an unsent row. A crash before this commit replays
    # the same interval, whose saved receipts suppress duplicates.
    store.set_cursor(int(high if high is not None else base),bid)
    store.update_recovery(bid,phase='idle',remaining=0,high=None,after=None,scan_complete=False,error=None,completed_at=time.time())
    return delivered


def retry_media_jobs(config,store):
    # A process lock releases on crashes, unlike a permanent 'processing'
    # flag. It also serializes manager-triggered and timed work per binding.
    with worker_lock(store, int(config['binding_id'])).with_suffix('.media.lock').open('a') as lock:
        try:
            _lock_exclusive(lock, blocking=False)
        except OSError:
            return
        _retry_media_jobs(config, store)


def _retry_media_jobs(config, store):
    from agents import media_retry
    from agents.image_original import AUTO_DELAYS, next_attempt_at
    for job in media_retry.due_jobs(store, config['binding_id'], time.time()):
        if (job['media_type'] != 'image_original' and time.time() >= next_attempt_at(store, job)
                and media_retry.handles(store, job, config)):
            media_retry.attempt(sys.modules[__name__], config, store, job)
            continue
        auto_original = store.setting(f"image-original-auto:{job['id']}",{}) if job['media_type']=='image_original' else {}
        if auto_original.get('active'):
            if config.get('media_auto_retry_enabled',True) is not True or config.get('image_original_auto_retry',True) is not True:
                with store.connect() as db:
                    db.execute("UPDATE media_jobs SET state='manual',error='自动补原图已关闭，可人工补发',updated_at=? WHERE id=?",(time.time(),job['id']))
                from agents.image_original import finish_auto_attempt
                finish_auto_attempt(store,job['id'])
                continue
            from agents.image_original import retry_status
            if time.time() < retry_status(store,job)['next_attempt_at']:
                continue
        manual = store.setting(f"media_retry_base:{job['id']}")
        baseline = int(manual or 0)
        limit = 3 if manual is not None else len(AUTO_DELAYS) + int(not auto_original.get('active'))
        attempts_this_round=max(0,job['attempts']-baseline)
        if attempts_this_round >= limit:
            with store.connect() as db: db.execute("UPDATE media_jobs SET state='manual',error=COALESCE(error,'自动重试已达到上限'),updated_at=? WHERE id=?",(time.time(),job['id']))
            if auto_original.get('active'):
                from agents.image_original import finish_auto_attempt
                finish_auto_attempt(store,job['id'])
            continue
        check_control(config,store)
        if time.time() < next_attempt_at(store, job):
            continue
        with store.connect() as db:db.execute("UPDATE media_jobs SET state='processing' WHERE id=?",(job['id'],))
        try:
            if job['media_type'] == 'image_original':
                from agents.image_original import recover
                recover(sys.modules[__name__],config,store,job)
            else:
                with store.connect() as db:
                    payload = db.execute('SELECT payload_json FROM messages WHERE id=?', (job['message_id'],)).fetchone()[0]
                send_row({**config,'_retry_media':True,'_retry_media_job_id':job['id']},json.loads(payload),{},store)
            with store.connect() as db:
                current=db.execute('SELECT state,attempts FROM media_jobs WHERE id=?',(job['id'],)).fetchone()
                if current['state'] in ('placeholder', 'pending', 'processing'):
                    attempts = max(job['attempts'] + 1, current['attempts'])
                    db.execute('UPDATE media_jobs SET state=?,attempts=?,updated_at=? WHERE id=?',
                               ('manual' if attempts-baseline >= limit else 'pending', attempts, time.time(), job['id']))
        except ControlChanged:
            with store.connect() as db:db.execute("UPDATE media_jobs SET state='pending' WHERE id=?",(job['id'],))
            raise
        except Exception as exc:
            with store.connect() as db:
                attempts=max(job['attempts']+1,db.execute('SELECT attempts FROM media_jobs WHERE id=?',(job['id'],)).fetchone()[0])
                state='manual' if isinstance(exc,DeliveryUncertain) or attempts-baseline >= limit else 'pending'
                db.execute("UPDATE media_jobs SET state=?,attempts=?,error=?,updated_at=? WHERE id=?",(state,attempts,safe_error(exc),time.time(),job['id']))
        if auto_original.get('active'):
            from agents.image_original import finish_auto_attempt
            finish_auto_attempt(store,job['id'])


def expire_failed_media(config,store):
    root=Path(config.get('media_dir',MEDIA_DIR)).expanduser()
    with store.connect() as db:
        jobs=db.execute("""SELECT id,staging_path FROM media_jobs
                           WHERE state IN ('failed','placeholder','manual')
                             AND COALESCE(source_ref,'') NOT LIKE 'join-history:%'
                             AND updated_at<? AND staging_path IS NOT NULL""", (time.time()-7*86400,)).fetchall()
        for job in jobs:
            from integrations.file_messages import safe_local
            path = Path(job['staging_path'])
            if db.execute("SELECT 1 FROM media_jobs WHERE staging_path=? AND id!=? AND state!='uploaded'",
                          (str(path), job['id'])).fetchone():
                continue
            if safe_local(path, [root]):
                path.unlink(missing_ok=True)
            db.execute('UPDATE media_jobs SET staging_path=NULL WHERE id=?',(job['id'],))


def reader_wakeup_loop(config: dict[str, Any], wakeup: threading.Event, stopped: threading.Event) -> None:
    """Use Rion's read-only watch as a hint; sync-page remains authoritative."""
    store = MirrorStore(config['sqlite_file'])
    metadata_watch = True
    while not stopped.is_set():
        cursor = store.get_cursor(int(config['binding_id']))
        cmd = [str(WECHAT_READER), 'watch', '--talker', config['wechat_talker'],
               '--since-local-id', str(cursor), '--follow', '--jsonl',
               '--poll-interval', '2', '--limit', '100', '--scan-limit', '1000']
        if metadata_watch:
            cmd = [str(WECHAT_READER),'watch-changes','--poll-interval','1']
        proc = None
        try:
            proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while not stopped.is_set() and proc.poll() is None:
                    for _key, _mask in selector.select(timeout=0.5):
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk: break
                        # Rows are only wake-up signals. Never log or trust this
                        # stream for ordering; recover_once scans the durable DB.
                        wakeup.set()
                # Drain a final chunk from a reader that exited after emitting.
                if proc.poll() is not None and not stopped.is_set():
                    if os.read(proc.stdout.fileno(), 65536):wakeup.set()
        except (OSError, ValueError):
            pass  # Keep the normal poll as the safety net.
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=2)
                except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=2)
            if proc is not None and proc.stdout:proc.stdout.close()
            if proc is not None and proc.returncode == 2:
                metadata_watch = False  # Older reader: retain the original watch fallback.
        stopped.wait(5)


def realtime_wakeup_loop(config: dict[str, Any], wakeup: threading.Event, stopped: threading.Event) -> None:
    """Wake the worker as soon as the reader reports source changes.

    Subscribes to the adapter's SSE change stream (WeChatDataAnalysis on
    Windows; other readers may expose the same shape). The event only skips
    the remaining poll wait — every scan still runs the regular cursor and
    receipt pipeline via recover_once. Reconnects periodically on failure.
    """
    base = str(config.get('realtime_stream_url') or os.environ.get('WDA_BASE', 'http://localhost:10392')).rstrip('/')
    url = base + '/api/chat/realtime/stream'
    while not stopped.wait(5):
        try:
            request = urllib.request.Request(url, headers={'Accept': 'text/event-stream'})
            with urllib.request.urlopen(request, timeout=600) as response:
                wakeup.set()  # a fresh stream counts as one immediate scan
                for raw in response:
                    if stopped.is_set():
                        return
                    line = raw.decode('utf-8', 'replace').strip()
                    if line.startswith('data:'):
                        wakeup.set()
        except (OSError, ValueError):
            continue  # dropped stream; retry after the wait above


def stream(config, state=None):
    from agents.scan_schedule import ScanSchedule
    from agents.image_original import next_retry_delay
    from integrations.queue_wake import QueueWake
    from integrations.kqueue_watch import PROFILES
    reader = str(config.get('wechat_reader') or WECHAT_READER)
    mode = config.get('profile_mode', 'balanced')
    native = rpc.native(reader)
    interval = config.get('interval', config.get('poll_interval'))
    schedule = ScanSchedule(0 if native else config.get('source_min_interval', 10),
                            interval or (PROFILES[mode][3] if native else 600))
    store=MirrorStore(config['sqlite_file']); store.initialize()
    bid=int(config['binding_id']); token=store.acquire_lease(bid)
    stopped=threading.Event()
    wakeup = QueueWake(store)
    listener = rpc.Listener(wakeup)
    from integrations.poll_guard import PollGuard
    guard = PollGuard(interval or PROFILES[mode][3])
    previous_failure = None
    from agents.group_names import group_name_loop
    threading.Thread(target=group_name_loop,args=(dict(config),store,stopped),daemon=True).start()
    if config.get('realtime_wakeup'):
        threading.Thread(target=realtime_wakeup_loop,args=(config,wakeup,stopped),daemon=True).start()
    if native:
        listener.start(reader, [config['wechat_talker']], mode, interval)
    elif str(config.get('reader_wakeup', '')).lower() in {'true', '1', 'yes'}:
        threading.Thread(target=reader_wakeup_loop,args=(config,wakeup,stopped),daemon=True).start()
    try:
        media_due = time.monotonic() + next_retry_delay(store, bid)
        was_paused=False
        while True:
            binding=store.get_worker_state(bid)
            if not binding:return
            control=binding['control_status']
            if control=='stopped' or binding['archived'] or not binding['enabled']: return
            if control=='paused':
                if not was_paused:store.update_recovery(bid,phase='paused')
                was_paused = True
                wakeup.clear()
                wakeup.wait_change(float('inf'))
                continue
            if was_paused:
                guard.last = None
                schedule.request(time.monotonic());media_due=0;was_paused=False
            if wakeup.is_set():
                # Clear before the scan; notifications arriving during it must
                # remain pending. Repeated requests never postpone a deadline.
                wakeup.clear()
                guard.last = None
                schedule.request(time.monotonic())
            if schedule.ready(time.monotonic()):
                try:
                    schedule.begin(time.monotonic())
                    sample = guard.probe(reader, (bid, config['wechat_talker'], store.get_cursor(bid)))
                    if guard.quiet(sample):
                        delivered = 0
                    else:
                        from agents.manage import profile_list
                        profile_list(store)
                        check_control(config,store)
                        delivered=recover_once(config,store)
                        previous_failure = None
                        guard.commit(sample)
                    schedule.finish(time.monotonic(),delivered)
                    if delivered:
                        media_due = time.monotonic() + next_retry_delay(store, bid)
                except ControlChanged:
                    schedule.request(time.monotonic());stopped.wait(0.5);continue
                except Exception as exc:
                    phase='needs_review' if isinstance(exc,DeliveryUncertain) else 'disconnected'
                    failure = phase, safe_error(exc)
                    if failure != previous_failure or store.recovery(bid).get('phase') != phase:
                        store.update_recovery(bid,phase=phase,error=failure[1],failed_at=time.time())
                        previous_failure = failure
                    print(f'同步暂缓 binding={bid}: {safe_error(exc)}',file=sys.stderr,flush=True)
                    schedule.fail(time.monotonic());stopped.wait(0.5);continue
            if time.monotonic()>=media_due:
                try:
                    check_control(config,store)
                    retry_media_jobs(config,store)
                    expire_failed_media(config,store)
                    media_due = time.monotonic() + next_retry_delay(store, bid)
                except ControlChanged:
                    stopped.wait(0.5);continue
                except Exception as exc:
                    print(f'媒体处理暂缓 binding={bid}: {safe_error(exc)}',file=sys.stderr,flush=True)
                    media_due=time.monotonic()+min(60,schedule.poll_interval)
            now=time.monotonic()
            if wakeup.wait_change(min(schedule.due_at, media_due) - now):
                media_due = time.monotonic() + next_retry_delay(store, bid)
    finally:
        stopped.set()
        listener.close()
        wakeup.close()
        store.release_lease(token,bid)


def worker_lock(store,bid):
    directory=store.path.resolve().parent/'locks';directory.mkdir(parents=True,exist_ok=True)
    return directory/f'binding-{bid}.lock'


def main():
    # JSON on stdout must be stable UTF-8 for every consumer; Windows pipes
    # would otherwise fall back to the local code page.
    for pipe in (sys.stdout, sys.stderr):
        if hasattr(pipe, 'reconfigure'):
            pipe.reconfigure(encoding='utf-8', errors='replace')
    parser=argparse.ArgumentParser()
    parser.add_argument('command',nargs='?',choices=('run','start','stop','pause','resume','status'),default='run')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG)
    parser.add_argument('--db',type=Path)
    parser.add_argument('--binding-id',type=int,default=1)
    parser.add_argument('--profile-mode', choices=('balanced','eco','fast'))
    parser.add_argument('--interval', type=float)
    parser.add_argument('--once',action='store_true',help='Read one source page without sending or advancing cursor')
    args=parser.parse_args();config=runtime_paths(load_json(args.config,{}))
    if args.profile_mode:
        config['profile_mode'] = args.profile_mode
    if args.interval is not None:
        config['interval'] = args.interval
    # A configured reader path must hold for every process in the chain
    # (manager, spawner, worker) regardless of inherited environment.
    reader_override = str(config.get('wechat_reader') or '').strip()
    if reader_override:
        global WECHAT_READER
        os.environ['WECHAT_READER'] = reader_override
        WECHAT_READER = Path(reader_override)
    if args.db: config['sqlite_file']=str(args.db.resolve())
    store=MirrorStore(config['sqlite_file']);store.initialize(config)
    bid=args.binding_id;binding=store.get_binding(bid)
    if not binding:
        print(json.dumps({'error':'绑定不存在，请先完成管理台引导'},ensure_ascii=False));return 2
    config.update(binding);config['binding_id']=bid;config['_guard']=True;config['_check_profile']=True
    if args.once:
        print(json.dumps(source_page(config,store.get_cursor(bid)),ensure_ascii=False));return 0
    if args.command=='status':
        print(json.dumps(store.status(bid),ensure_ascii=False,indent=2));return 0
    if args.command in {'stop','pause','resume'}:
        value={'stop':'stopped','pause':'paused','resume':'running'}[args.command]
        store.set_control(bid,value,reason='manual '+args.command)
        # Worker checks control between rows and while idle. No blind PID kill
        # (a stale PID may refer to a different process).
        if args.command=='stop':
            deadline=time.monotonic()+8
            while time.monotonic()<deadline and store.status(bid)['worker']['alive']: time.sleep(0.2)
        print(json.dumps(store.status(bid),ensure_ascii=False,indent=2));return 0
    if binding['archived'] or not binding['enabled']:
        raise ValueError('已归档或停用的绑定不能启动')
    profile=next((p for p in store.list_profiles() if p['app_id']==binding['lark_app_id']),None)
    if not profile or not profile['enabled']: raise ValueError('发送应用已停用或缺失')
    if args.command=='start':
        # A launch lock serializes simultaneous UI/CLI starts while the child
        # acquires its lifetime lock. Dead leases never defeat the file lock.
        with worker_lock(store,bid).with_suffix('.launch').open('a') as launch:
            _lock_exclusive(launch,blocking=True)
            with worker_lock(store,bid).open('a') as check:
                try: _lock_exclusive(check,blocking=False)
                except OSError:
                    print(json.dumps(store.status(bid),ensure_ascii=False));return 0
                _unlock(check)
            store.set_control(bid,'running',reason='manual start')
            log=Path(config['log_dir'])/f'binding-{bid}.log';log.parent.mkdir(parents=True,exist_ok=True)
            with log.open('a', encoding='utf-8', errors='replace') as out:
                options = ['--profile-mode', args.profile_mode] if args.profile_mode else []
                if args.interval is not None:
                    options.extend(['--interval', str(args.interval)])
                child=subprocess.Popen([sys.executable,'-m','agents.wechat_feishu_mirror','run','--config',str(args.config.resolve()),'--db',str(store.path.resolve()),'--binding-id',str(bid),*options],cwd=ROOT,stdout=out,stderr=subprocess.STDOUT,start_new_session=True)
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if child.poll() is not None: raise RuntimeError('Worker 启动失败，请查看绑定日志')
                if store.status(bid)['worker']['alive']: break
                time.sleep(0.1)
            print(json.dumps(store.status(bid),ensure_ascii=False));return 0
    with worker_lock(store,bid).open('a') as lock:
        try: _lock_exclusive(lock,blocking=False)
        except OSError: return 1
        def stop(signum, frame): raise KeyboardInterrupt
        signal.signal(signal.SIGTERM,stop)
        try: stream(config)
        except KeyboardInterrupt: pass
    return 0


if __name__=='__main__': raise SystemExit(main())
