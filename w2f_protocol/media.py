"""Shared media, link, reply, and best-effort placeholder contracts (stdlib only)."""
from __future__ import annotations

import base64
import html
import mimetypes
import re
import urllib.parse
import xml.etree.ElementTree as ET

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_MEDIA_BYTES = 30 * 1024 * 1024
MAX_ATTACHMENTS_PER_EVENT = 10

SUPPORTED_KINDS = frozenset({
    'text', 'image', 'file', 'link', 'article', 'url', 'reply', 'quote',
    'voice', 'audio', 'video', 'sticker', 'emoji', 'channel_video',
    'miniapp', 'forward', 'forward_chat', 'merged_forward',
    'chat_history', 'history', 'location', 'contact_card', 'card',
    'redpacket', 'transfer', 'recall', 'system', 'media', 'placeholder',
    'appmsg',
})

NORMALIZED_EVENT_TYPES = frozenset({
    'text', 'image', 'file', 'link', 'reply', 'voice', 'video', 'sticker', 'placeholder',
})

ATTACHMENT_KINDS = frozenset({'image', 'file', 'video', 'audio', 'sticker'})
ATTACHMENT_STATUSES = frozenset({'pending_upload', 'missing', 'too_large'})

MEDIA_KIND_LABELS = {
    'image': '图片',
    'file': '文件',
    'video': '视频',
    'voice': '语音',
    'audio': '语音',
    'sticker': '表情',
    'emoji': '表情',
    'reply': '引用回复',
    'quote': '引用回复',
    'channel_video': '视频号',
    'miniapp': '小程序',
    'forward': '转发聊天记录',
    'forward_chat': '转发聊天记录',
    'merged_forward': '转发聊天记录',
    'chat_history': '转发聊天记录',
    'history': '转发聊天记录',
    'location': '位置',
    'contact_card': '名片',
    'card': '名片',
    'redpacket': '红包',
    'transfer': '转账',
    'recall': '撤回消息',
    'system': '系统消息',
    'media': '媒体',
    'appmsg': '富文本消息',
    'placeholder': '消息',
}

_HEX64_RE = re.compile(r'[a-f0-9]{64}')
_HEX32_RE = re.compile(r'[a-f0-9]{32}')
_EXT_MAP = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'GIF87a', 'image/gif'),
    (b'GIF89a', 'image/gif'),
    (b'BM', 'image/bmp'),
    (b'%PDF-', 'application/pdf'),
)
_RICH_KEYS = frozenset({'event_type', 'attachments', 'link', 'reply', 'placeholder', 'voice_transcript'})
_SAFE_ATTACHMENT_KEYS = frozenset({
    'part_index', 'kind', 'filename', 'content_type', 'byte_size',
    'sha256', 'thumbnail_only', 'status', 'reason',
})
_SAFE_LINK_KEYS = frozenset({'title', 'url', 'description', 'cover_url'})
_SAFE_REPLY_KEYS = frozenset({
    'reply_to_local_id', 'reply_to_server_id', 'quoted_sender',
    'quoted_sender_wxid', 'quoted_preview',
})
_SAFE_PLACEHOLDER_KEYS = frozenset({'kind', 'label', 'summary', 'reason'})


def _clean_str(value, limit=4096):
    if not isinstance(value, str):
        return ''
    cleaned = value.replace('\x00', '').strip()
    if len(cleaned.encode('utf-8')) <= limit:
        return cleaned
    while cleaned and len(cleaned.encode('utf-8')) > limit:
        cleaned = cleaned[:-1]
    return cleaned


def safe_filename(name, default='attachment.bin'):
    """Sanitize a filename while preserving extension and UTF-8 length limits."""
    raw = str(name or '')
    cleaned = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', '_', raw).strip(' .')
    if not cleaned:
        return default
    stem, dot, suffix = cleaned.rpartition('.')
    if not dot or len(suffix) > 16 or not stem:
        stem, dot, suffix = cleaned, '', ''
    while stem and len((stem + dot + suffix).encode('utf-8')) > 200:
        stem = stem[:-1]
    result = stem + dot + suffix
    return result or default


def valid_http_url(value):
    """Validate an HTTP(S) URL without altering query parameters or escaping."""
    if not isinstance(value, str):
        return ''
    text = value.strip()
    if not text or '\x00' in text or len(text.encode('utf-8')) > 2048:
        return ''
    if any(ord(ch) < 32 or ch.isspace() for ch in text):
        return ''
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return ''
    if parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname:
        return ''
    return text


def detect_content_type(filename, head=b'', default='application/octet-stream'):
    """Detect MIME type from magic bytes first, then filename extension."""
    data = head or b''
    for magic, mime in _EXT_MAP:
        if data.startswith(magic):
            return mime
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if len(data) >= 12 and data[4:8] == b'ftyp':
        return 'video/mp4'
    if data.startswith(b'OggS'):
        return 'audio/ogg'
    if data.startswith(b'ID3') or data[:2] in {b'\xff\xfb', b'\xff\xf3', b'\xff\xf2'}:
        return 'audio/mpeg'
    guessed, _ = mimetypes.guess_type(str(filename or ''))
    if guessed:
        return guessed
    if data.startswith(b'PK\x03\x04'):
        return 'application/zip'
    return default


def _parse_xml_root(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    start = text.find('<')
    if start < 0:
        return None
    snippet = text[start:]
    if '<!DOCTYPE' in snippet.upper() or '<!ENTITY' in snippet.upper():
        return None
    try:
        return ET.fromstring(snippet)
    except ET.ParseError:
        return None


def _xml_from_row(row):
    for field in ('content', 'text'):
        root = _parse_xml_root(row.get(field))
        if root is not None:
            return root
    return None


def _appmsg_node(root):
    if root is None:
        return None
    return root if root.tag == 'appmsg' else root.find('.//appmsg')


def parse_link_metadata(row):
    """Extract normalized link/article fields from reader metadata or type-5 XML."""
    if not isinstance(row, dict):
        return None
    for key in ('link', 'article'):
        supplied = row.get(key)
        if isinstance(supplied, dict):
            title = _clean_str(supplied.get('title') or '', 512)
            url = valid_http_url(supplied.get('url') or '')
            description = _clean_str(supplied.get('description') or supplied.get('des') or '', 1024)
            cover_url = valid_http_url(
                supplied.get('cover_url') or supplied.get('coverUrl')
                or supplied.get('thumbUrl') or supplied.get('thumburl') or '',
            )
            if title or url or description:
                return dict(title=title, url=url, description=description, cover_url=cover_url)

    kind = str(row.get('kind_name') or '').strip().lower()
    if kind in {'link', 'article', 'url'}:
        url = valid_http_url(row.get('url') or '')
        title = _clean_str(row.get('title') or '', 512)
        description = _clean_str(row.get('description') or row.get('des') or '', 1024)
        cover_url = valid_http_url(row.get('cover_url') or row.get('thumburl') or '')
        if url or title or description:
            return dict(title=title, url=url, description=description, cover_url=cover_url)

    root = _xml_from_row(row)
    app = _appmsg_node(root)
    if app is not None and (app.findtext('type') or '').strip() == '5':
        title = _clean_str(app.findtext('title') or '', 512)
        url = valid_http_url(app.findtext('url') or '')
        description = _clean_str(app.findtext('des') or '', 1024)
        cover_url = valid_http_url(app.findtext('thumburl') or '')
        return dict(title=title, url=url, description=description, cover_url=cover_url)

    if kind in {'link', 'article', 'url'}:
        raw_text = _clean_str(row.get('text') or '', 2048)
        urls = re.findall(r'https?://[^\s<>"\']+', raw_text)
        url = valid_http_url(urls[0]) if urls else ''
        title = _clean_str(row.get('title') or '', 512)
        description = _clean_str(raw_text if raw_text != url else '', 1024)
        return dict(title=title, url=url, description=description, cover_url='')
    return None


def parse_file_metadata(row):
    """Extract normalized file attachment metadata from reader fields or type-6/74 XML."""
    if not isinstance(row, dict):
        return None
    supplied = row.get('file')
    if isinstance(supplied, dict):
        name = safe_filename(supplied.get('name') or supplied.get('filename') or row.get('filename') or '')
        raw_size = supplied.get('size') if 'size' in supplied else supplied.get('expected_size')
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
        md5 = str(supplied.get('md5') or '').strip().lower()
        md5 = md5 if _HEX32_RE.fullmatch(md5) else ''
        app_type = supplied.get('app_type')
        app_type = int(app_type) if isinstance(app_type, int) and not isinstance(app_type, bool) else 6
        return dict(filename=name, expected_size=size, md5=md5, app_type=app_type)

    root = _xml_from_row(row)
    app = _appmsg_node(root)
    if app is not None:
        raw_type = (app.findtext('type') or '').strip()
        if raw_type in {'6', '74'}:
            title = safe_filename(app.findtext('title') or '')
            size_text = (app.findtext('appattach/totallen') or '').strip()
            size = int(size_text) if re.fullmatch(r'[0-9]{1,15}', size_text) else 0
            md5_text = (app.findtext('md5') or app.findtext('appattach/filemd5') or '').strip().lower()
            md5 = md5_text if _HEX32_RE.fullmatch(md5_text) else ''
            return dict(filename=title, expected_size=size, md5=md5, app_type=int(raw_type))

    if str(row.get('kind_name') or '').strip().lower() == 'file':
        name = safe_filename(row.get('filename') or row.get('title') or '')
        raw_size = row.get('byte_size') or row.get('size') or 0
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
        md5 = str(row.get('md5') or '').strip().lower()
        md5 = md5 if _HEX32_RE.fullmatch(md5) else ''
        return dict(filename=name, expected_size=size, md5=md5, app_type=6)
    return None


def parse_reply_metadata(row):
    """Extract normalized reply/quote metadata from reader fields or type-57 <refermsg> XML."""
    if not isinstance(row, dict):
        return None
    raw_text = _clean_str(row.get('text') or '', 8192)
    plain_text_body = '' if raw_text.startswith('<') else raw_text

    for key in ('reply', 'quote'):
        supplied = row.get(key)
        if isinstance(supplied, dict):
            local_id = supplied.get('reply_to_local_id')
            if local_id is None:
                local_id = supplied.get('local_id')
            if type(local_id) is not int or local_id < 1:
                local_id = None
            server_id = _clean_str(str(supplied.get('reply_to_server_id') or supplied.get('server_id') or ''), 128)
            sender = _clean_str(supplied.get('quoted_sender') or supplied.get('sender') or '', 256)
            sender_wxid = _clean_str(supplied.get('quoted_sender_wxid') or supplied.get('sender_wxid') or '', 256)
            if sender_wxid.lower().endswith('@chatroom'):
                sender_wxid = ''
            preview = _clean_str(supplied.get('quoted_preview') or supplied.get('content') or '', 1024)
            reply_body = _clean_str(supplied.get('reply_body') or plain_text_body, 8192)
            if local_id or server_id or sender or preview:
                return dict(
                    reply_to_local_id=local_id,
                    reply_to_server_id=server_id,
                    quoted_sender=sender or '未知发言人',
                    quoted_sender_wxid=sender_wxid,
                    quoted_preview=preview or '[原消息内容不可用]',
                    reply_body=reply_body,
                )

    has_top_level = any(
        k in row for k in ('reply_to_local_id', 'reply_to_server_id', 'quoted_sender', 'quoted_preview')
    )
    if has_top_level:
        local_id = row.get('reply_to_local_id')
        if type(local_id) is not int or local_id < 1:
            local_id = None
        server_id = _clean_str(str(row.get('reply_to_server_id') or ''), 128)
        sender = _clean_str(row.get('quoted_sender') or '', 256)
        sender_wxid = _clean_str(row.get('quoted_sender_wxid') or '', 256)
        if sender_wxid.lower().endswith('@chatroom'):
            sender_wxid = ''
        preview = _clean_str(row.get('quoted_preview') or '', 1024)
        if local_id or server_id or sender or preview:
            return dict(
                reply_to_local_id=local_id,
                reply_to_server_id=server_id,
                quoted_sender=sender or '未知发言人',
                quoted_sender_wxid=sender_wxid,
                quoted_preview=preview or '[原消息内容不可用]',
                reply_body=plain_text_body,
            )

    root = _xml_from_row(row)
    if root is not None:
        parent = root.find('.//refermsg')
        if parent is not None:
            app = _appmsg_node(root)
            reply_body = _clean_str((app.findtext('title') if app is not None else '') or '', 8192)
            sender = _clean_str(parent.findtext('displayname') or '', 256) or '未知发言人'
            server_id = _clean_str(parent.findtext('svrid') or '', 128)
            sender_wxid = ''
            for tag in ('chatusr', 'fromusr'):
                cand_wxid = _clean_str(parent.findtext(tag) or '', 256)
                if cand_wxid and not cand_wxid.lower().endswith('@chatroom'):
                    sender_wxid = cand_wxid
                    break
            preview_raw = (parent.findtext('content') or '').strip()
            if preview_raw.startswith('<'):
                nested = _parse_xml_root(html.unescape(preview_raw))
                if nested is not None:
                    preview = _clean_str(
                        nested.findtext('.//title') or nested.findtext('.//des') or '[媒体或富文本]', 1024,
                    )
                else:
                    preview = '[媒体或富文本]'
            else:
                preview = _clean_str(preview_raw, 1024)
            return dict(
                reply_to_local_id=None,
                reply_to_server_id=server_id,
                quoted_sender=sender,
                quoted_sender_wxid=sender_wxid,
                quoted_preview=preview or '[原消息内容不可用]',
                reply_body=reply_body or plain_text_body,
            )
    return None


def _channel_page_from_ids(object_id, nonce):
    parts = str(nonce or '').split('_')
    if len(parts) not in {1, 5, 7}:
        return ''
    numeric = parts[:-1] if len(parts) == 7 else parts
    if any(not re.fullmatch(r'[0-9]{1,20}', part) for part in [str(object_id or ''), *numeric]):
        return ''
    if len(parts) == 7 and not re.fullmatch(
        r'(?:[0-9a-fA-F]{8,64}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})', parts[-1],
    ):
        return ''
    identifiers = [int(object_id), int(parts[0])]
    if any(value >= 1 << 64 for value in identifiers):
        return ''
    oid, nid = [
        base64.urlsafe_b64encode(value.to_bytes(8, 'big')).decode('ascii').rstrip('=')
        for value in identifiers
    ]
    return f'https://channels.weixin.qq.com/web/pages/feed?oid={oid}&nid={nid}'


def _safe_channel_url(value):
    url = valid_http_url(value)
    if not url:
        return ''
    parsed = urllib.parse.urlsplit(url)
    private_keys = (
        'encfilekey', 'token', 'urltoken', 'aeskey', 'authkey',
        'auth_key', 'access_token', 'refresh_token', 'signature',
    )
    pattern = r'(?:^|[?&#;=/])(?:' + '|'.join(private_keys) + r')='
    for comp in (parsed.query, parsed.fragment):
        cur = comp
        for _ in range(4):
            if re.search(pattern, cur, re.I) or re.search(r'(?:https?:)?[/\\]{2}', cur, re.I):
                return ''
            dec = urllib.parse.unquote(cur)
            if dec == cur:
                break
            cur = dec
        else:
            return ''
    if parsed.hostname == 'weixin.qq.com' and re.fullmatch(r'/sph/[A-Za-z0-9_-]+/?', parsed.path):
        return url
    if parsed.hostname == 'channels.weixin.qq.com':
        return url
    return ''


def _summarize_channel_video(row):
    root = _xml_from_row(row)
    app = _appmsg_node(root)
    feed = None if root is None else (root if root.tag == 'finderFeed' else root.find('.//finderFeed'))
    title = _clean_str((app.findtext('title') if app is not None else '') or '', 256)
    desc = _clean_str((feed.findtext('desc') if feed is not None else '') or '', 512)
    creator = _clean_str((feed.findtext('nickname') if feed is not None else '') or '', 128)
    if not desc or '升级' in desc or '版本不支持' in desc:
        desc = ''
    if not desc and title and '升级' not in title and '版本不支持' not in title:
        desc = title
    share_url = ''
    for candidate in (
        app.findtext('url') if app is not None else '',
        feed.findtext('url') if feed is not None else '',
        feed.findtext('shareUrl') if feed is not None else '',
        row.get('url') or '',
    ):
        share_url = _safe_channel_url(candidate)
        if share_url:
            break
    if not share_url and feed is not None:
        share_url = _channel_page_from_ids(feed.findtext('objectId'), feed.findtext('objectNonceId'))
    lines = ['[视频号]' + (f' {desc}' if desc else '')]
    if creator:
        lines.append(f'作者：{creator}')
    if share_url:
        lines.append(share_url)
    elif not desc:
        lines.append('[视频号内容暂不可直达，请查看微信原群]')
    return '\n'.join(lines)


def _summarize_miniapp(row):
    root = _xml_from_row(row)
    app = _appmsg_node(root)
    title = _clean_str(
        (app.findtext('title') if app is not None else '')
        or row.get('title') or '',
        256,
    )
    source = _clean_str(
        (app.findtext('sourcedisplayname') if app is not None else '')
        or (app.findtext('weappinfo/weappiconurl') and '')
        or row.get('source') or '',
        128,
    )
    if not title:
        raw_text = _clean_str(row.get('text') or '', 256)
        if raw_text and not raw_text.startswith('<'):
            title = raw_text
    if title and title != '[小程序]':
        prefix = f'[小程序] {title}'
        return f'{prefix}（{source}）' if source else prefix
    return f'[小程序：{source}]' if source else '[小程序消息，暂不支持完整还原]'


def parse_best_effort_placeholder(row, reason=''):
    """Build a safe, non-XML best-effort placeholder for unsupported or missing-media items."""
    kind = str(row.get('kind_name') or 'placeholder').strip().lower()
    label = MEDIA_KIND_LABELS.get(kind, '消息')
    raw_text = _clean_str(row.get('text') or '', 2048)

    if kind in {'voice', 'audio'}:
        transcript = _clean_str(row.get('voice_transcript') or row.get('voiceTranscript') or '', 4096)
        if transcript:
            return dict(kind='voice', label='语音', summary=f'[语音] {transcript}', reason=reason)
        return dict(
            kind='voice', label='语音',
            summary='[语音资源不可用，待人工排查]' if reason else '[语音消息]',
            reason=reason or 'no_transcript_or_audio',
        )

    if kind == 'channel_video':
        return dict(
            kind='channel_video', label='视频号',
            summary=_summarize_channel_video(row),
            reason=reason or 'best_effort_channel_video',
        )

    if kind == 'miniapp':
        return dict(
            kind='miniapp', label='小程序',
            summary=_summarize_miniapp(row),
            reason=reason or 'best_effort_miniapp',
        )

    if kind in {'forward', 'forward_chat', 'merged_forward', 'chat_history', 'history'}:
        items = row.get('forward_items')
        if isinstance(items, list) and items:
            lines = ['[转发聊天记录]']
            for item in items[:8]:
                if isinstance(item, dict):
                    s = _clean_str(item.get('sender') or '未知发言人', 64)
                    b = _clean_str(item.get('body') or '[原消息内容不可用]', 256)
                    lines.append(f'{s}：{b}')
            if len(items) > 8:
                lines.append(f'…（共 {len(items)} 条，仅展示前 8 条）')
            return dict(kind='forward_chat', label='转发聊天记录', summary='\n'.join(lines), reason=reason or 'best_effort_forward')
        root = _xml_from_row(row)
        app = _appmsg_node(root)
        title = _clean_str((app.findtext('title') if app is not None else '') or '', 256)
        summary = f'[转发聊天记录] {title}' if title else '[转发聊天记录内容暂不可用]'
        return dict(kind='forward_chat', label='转发聊天记录', summary=summary, reason=reason or 'best_effort_forward')

    if kind in {'image', 'file', 'video', 'sticker', 'emoji'}:
        name_part = ''
        if kind == 'file':
            fmeta = parse_file_metadata(row)
            if fmeta and fmeta.get('filename'):
                name_part = ' ' + fmeta['filename']
        if reason == 'too_large':
            summary = f'[{label}超过大小上限，未发送，待人工排查]{name_part}'
        elif reason == 'missing_pending':
            summary = f'[文件尚未就绪，等待补发]{name_part}'
        else:
            summary = f'[{label}资源不可用，待人工排查]{name_part}'
        return dict(kind=kind, label=label, summary=summary, reason=reason or 'resource_missing')

    if raw_text and not raw_text.startswith('<'):
        if raw_text.startswith('[') and raw_text.endswith(']'):
            summary = raw_text
        elif kind in {'location', 'contact_card', 'card', 'redpacket', 'transfer', 'recall', 'system'}:
            summary = f'[{label}] {raw_text}' if label not in raw_text else raw_text
        else:
            summary = raw_text
    else:
        root = _xml_from_row(row)
        app = _appmsg_node(root)
        title = _clean_str((app.findtext('title') if app is not None else '') or '', 256)
        if title:
            summary = f'[{label}] {title}'
        else:
            summary = f'[{label}消息暂不支持完整还原]'
    return dict(kind=kind, label=label, summary=summary, reason=reason or 'best_effort_placeholder')


def classify_event_type(row):
    """Classify a reader message row into a normalized event_type."""
    if not isinstance(row, dict):
        raise ValueError('Message must be an object')
    kind = row.get('kind_name')
    if not isinstance(kind, str) or kind not in SUPPORTED_KINDS:
        raise ValueError(f'Unsupported kind_name: {kind!r}')
    explicit = row.get('event_type')
    if explicit is not None:
        if explicit == 'quote':
            return 'reply'
        if not isinstance(explicit, str) or explicit not in NORMALIZED_EVENT_TYPES:
            raise ValueError(f'Invalid event_type: {explicit!r}')
        return explicit

    if parse_reply_metadata(row) is not None or kind in {'reply', 'quote'}:
        return 'reply'
    if kind in {'image', 'video', 'file'}:
        return kind
    if kind in {'sticker', 'emoji'}:
        return 'sticker'
    if kind in {'voice', 'audio'}:
        return 'voice'
    if kind in {'link', 'article', 'url'}:
        return 'link'
    if kind in {'text', 'appmsg'}:
        if parse_file_metadata(row) is not None:
            return 'file'
        if parse_link_metadata(row) is not None:
            return 'link'
        root = _xml_from_row(row)
        app = _appmsg_node(root)
        if app is not None and (app.findtext('type') or '').strip() in {'33', '36'}:
            return 'placeholder'
        local_type = row.get('local_type')
        if kind == 'text' and local_type == 1:
            return 'text'
        return 'placeholder'
    return 'placeholder'


def is_ordinary_text(row):
    """True only for plain M1 text rows without rich link, reply, or attachment metadata."""
    if not isinstance(row, dict):
        return False
    if row.get('event_type') not in (None, 'text'):
        return False
    if row.get('kind_name') != 'text' or row.get('local_type') != 1 or not isinstance(row.get('text'), str):
        return False
    if any(k in row for k in ('attachments', 'link', 'article', 'reply', 'quote', 'placeholder', 'local_paths', 'resources')):
        return False
    if parse_reply_metadata(row) is not None or parse_link_metadata(row) is not None:
        return False
    return True


def validate_attachment_descriptor(att, expected_index):
    """Validate one normalized wire attachment descriptor (never includes local_paths)."""
    if not isinstance(att, dict):
        raise ValueError('Attachment must be an object')
    if not set(att) <= _SAFE_ATTACHMENT_KEYS:
        raise ValueError('Unexpected attachment fields')
    if type(att.get('part_index')) is not int or att['part_index'] != expected_index:
        raise ValueError('Invalid attachment part_index')
    if att.get('kind') not in ATTACHMENT_KINDS:
        raise ValueError('Invalid attachment kind')
    if not isinstance(att.get('filename'), str) or not att['filename'].strip() or len(att['filename'].encode('utf-8')) > 256:
        raise ValueError('Invalid attachment filename')
    if not isinstance(att.get('content_type'), str) or not att['content_type'].strip() or len(att['content_type'].encode('utf-8')) > 128:
        raise ValueError('Invalid attachment content_type')
    byte_size = att.get('byte_size')
    if type(byte_size) is not int or not 0 <= byte_size <= 9223372036854775807:
        raise ValueError('Invalid attachment byte_size')
    if type(att.get('thumbnail_only')) is not bool:
        raise ValueError('Invalid attachment thumbnail_only')
    status = att.get('status')
    if status not in ATTACHMENT_STATUSES:
        raise ValueError('Invalid attachment status')
    sha = att.get('sha256', '')
    if not isinstance(sha, str):
        raise ValueError('Invalid attachment sha256')
    if status == 'pending_upload':
        if byte_size <= 0 or not _HEX64_RE.fullmatch(sha):
            raise ValueError('Pending upload attachment requires positive byte_size and SHA-256')
    else:
        if sha != '' and not _HEX64_RE.fullmatch(sha):
            raise ValueError('Invalid attachment sha256')
    reason = att.get('reason', '')
    if not isinstance(reason, str) or len(reason.encode('utf-8')) > 256:
        raise ValueError('Invalid attachment reason')


def validate_rich_fields(message):
    """Validate normalized Slice 2 wire fields on an event message."""
    if not isinstance(message, dict):
        raise ValueError('Message must be an object')
    if 'local_paths' in message or 'resources' in message:
        raise ValueError('Client local_paths must never cross the wire')
    event_type = message.get('event_type')
    if event_type is not None and (
        not isinstance(event_type, str) or event_type not in (NORMALIZED_EVENT_TYPES | {'quote'})
    ):
        raise ValueError('Invalid event_type')

    attachments = message.get('attachments')
    if attachments is not None:
        if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS_PER_EVENT:
            raise ValueError('Invalid attachments list')
        for idx, att in enumerate(attachments):
            validate_attachment_descriptor(att, idx)

    link = message.get('link')
    if link is not None:
        if not isinstance(link, dict) or not set(link) <= _SAFE_LINK_KEYS:
            raise ValueError('Invalid link metadata')
        for key in ('title', 'description'):
            if key in link and (not isinstance(link[key], str) or len(link[key].encode('utf-8')) > 2048):
                raise ValueError('Invalid link text field')
        for key in ('url', 'cover_url'):
            if key in link:
                val = link[key]
                if not isinstance(val, str) or (val != '' and not valid_http_url(val)):
                    raise ValueError('Invalid link URL')

    reply = message.get('reply')
    if reply is not None:
        if not isinstance(reply, dict) or not set(reply) <= _SAFE_REPLY_KEYS:
            raise ValueError('Invalid reply metadata')
        lid = reply.get('reply_to_local_id')
        if lid is not None and (type(lid) is not int or lid < 1):
            raise ValueError('Invalid reply_to_local_id')
        for key, limit in (
            ('reply_to_server_id', 128),
            ('quoted_sender', 256),
            ('quoted_sender_wxid', 256),
            ('quoted_preview', 2048),
        ):
            if key in reply and (not isinstance(reply[key], str) or len(reply[key].encode('utf-8')) > limit):
                raise ValueError(f'Invalid {key}')

    placeholder = message.get('placeholder')
    if placeholder is not None:
        if not isinstance(placeholder, dict) or not set(placeholder) <= _SAFE_PLACEHOLDER_KEYS:
            raise ValueError('Invalid placeholder metadata')
        for key in _SAFE_PLACEHOLDER_KEYS:
            if key in placeholder and (not isinstance(placeholder[key], str) or len(placeholder[key].encode('utf-8')) > 4096):
                raise ValueError(f'Invalid placeholder {key}')

    if 'voice_transcript' in message and (
        not isinstance(message['voice_transcript'], str)
        or len(message['voice_transcript'].encode('utf-8')) > 8192
    ):
        raise ValueError('Invalid voice_transcript')
