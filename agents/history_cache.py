"""Strict, bounded join-history parsing and exact local cache access."""
from contextlib import contextmanager, ExitStack
from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import xml.etree.ElementTree as ET

from agents.media_images import V2, decode_frame, verified_image
from integrations import media_stage
from integrations.file_messages import MAX_FILE_BYTES, matches_file, safe_filename, safe_local
from integrations.forward_records import record_fields
from integrations.video_media import is_video


MAX_XML = 4 * 1024 * 1024
MAX_ITEMS = 500
KINDS = ('text', 'image', 'file', 'video')
INVITE = re.compile(
    r'(?:你|\$username\$)邀请(?:你|\$names\$)加入了群聊[，,。]?(?:并)?'
    r'(?:向(?:你|新成员))?(?:分享|共享)了(?:群)?(?:聊天记录|聊天历史|\$history\$)[。]?(?:\$revoke\$)?')
MD5 = re.compile('[a-fA-F0-9]{32}')


def require(condition):
    if not condition:
        raise ValueError('invalid_history')


def xml(raw, limit=MAX_XML):
    require(isinstance(raw, str) and len(raw) <= limit and len(raw.encode()) <= limit
            and '<!DOCTYPE' not in raw.upper() and '<!ENTITY' not in raw.upper())
    parser = ET.XMLPullParser(('start', 'end'))
    depth = count = 0
    root = None
    for offset in range(0, len(raw), 8192):
        parser.feed(raw[offset:offset+8192])
        for event, node in parser.read_events():
            if event == 'start':
                if root is None:
                    root = node
                count += 1
                depth += 1
                require(count <= 30000 and depth <= 24)
            else:
                depth -= 1
    parser.close()
    require(root is not None)
    return root


def one(node, path):
    found = node.findall(path)
    require(len(found) == 1)
    return found[0]


def field(node, path):
    child = one(node, path)
    require(not len(child))
    return (child.text or '').strip()


def number(value, limit):
    require(re.fullmatch('[1-9][0-9]{0,11}', value) and int(value) <= limit)
    return int(value)


def filename(value):
    require(value and len(value.encode()) <= 220 and safe_filename(value) == value and not re.fullmatch(
        r'(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])', value.split('.')[0].rstrip(), re.I))
    return value


def metadata(row):
    """None leaves ordinary system events to the existing renderer."""
    if type(row.get('local_type')) is not int or row['local_type'] != 10000:
        return None
    raw = row.get('content') or row.get('text')
    if not isinstance(raw, str) or len(raw) > 65536:
        return None
    try:
        raw = re.sub(r'^[\w@.-]{1,128}:\r?\n', '', raw.strip())
        root = xml(raw, 65536)
        require(root.tag == 'sysmsg' and root.get('type') == 'sysmsgtemplate')
        content = one(root, './/content_template')
        template = re.sub(r'[\s"“”]', '', field(content, 'template'))
        require(INVITE.fullmatch(template))
        nodes = [content, *content.findall('history')]
        nodes.extend(link for link in content.findall('link_list/link')
                     if link.get('name') == 'history' and link.get('hidden') != '1')
        require(len(root.findall('.//historyid')) == 1)
        node = next((n for n in nodes if n.find('historyid') is not None), None)
        require(node is not None)
        history = field(node, 'historyid')
        require(re.fullmatch('[A-Za-z0-9_-]{1,96}', history))
        digest = field(node, 'md5')
        require(MD5.fullmatch(digest))
        name = field(node, 'filename') if node.find('filename') is not None else history
        return dict(history=history, name=filename(name), md5=digest.lower(),
                    size=number(field(node, 'filelength'), MAX_XML),
                    count=number(field(node, 'msgcount'), MAX_ITEMS))
    except (ET.ParseError, ValueError):
        return None


def records(data, meta, config):
    require(len(data) == meta['size'] and hashlib.md5(data).hexdigest() == meta['md5'])
    root = xml(data.decode('utf-8'))
    require(root.tag in ('msg', 'appmsg') and len(list(root.iter('appmsg'))) == 1
            and len(list(root.iter('recorditem'))) == 1)
    app = root if root.tag == 'appmsg' else one(root, 'appmsg')
    if app.find('type') is not None:
        require(field(app, 'type') == '19')
    record = one(app, 'recorditem')
    if (record.text or '').strip():
        require(not len(record))
        record = xml(record.text.strip())
        require(record.tag in ('recordinfo', 'recorditem'))
    elif record.find('recordinfo') is not None:
        require(len(record) == 1)
        record = record[0]
    require(len(list(record.iter('datalist'))) == 1)
    items = one(record, 'datalist')
    require(len(items) == meta['count'] and len(list(record.iter('dataitem'))) == len(items))
    if 'count' in items.attrib:
        require(number(items.get('count'), MAX_ITEMS) == len(items))
    limit = config.get('join_history_max_items', 100)
    allowed = config.get('join_history_types', list(KINDS))
    require(type(limit) is int and 0 <= limit <= MAX_ITEMS and isinstance(allowed, list)
            and all(kind in KINDS for kind in allowed))
    result = []
    for index, node in enumerate(items):
        require(node.tag == 'dataitem' and re.fullmatch('[0-9]{1,3}', node.get('datatype', '')))
        sender, body, kind = record_fields(node)
        stamp = number(field(node, 'srcMsgCreateTime' if node.find('srcMsgCreateTime') is not None
                             else 'sourcetime'), 4102444800)
        require(sender.strip() and len(sender.encode()) <= 256)
        item = dict(index=index, sender=sender, kind=kind, time=stamp)
        if kind == 'text':
            require(body.strip())
            item['body'] = body
        elif kind in ('file', 'image', 'video'):
            digest = field(node, 'fullmd5')
            require(MD5.fullmatch(digest))
            media = dict(size=number(field(node, 'datasize'), MAX_FILE_BYTES), md5=digest.lower())
            if kind != 'image':
                media['name'] = filename(field(node, 'datatitle'))
            item['media'] = media
        if kind in allowed:
            result.append(item)
    return sorted(result, key=lambda item: (item['time'], item['index']))[:limit]


def checked_root(value):
    """Only macOS system aliases are allowed on the way to a configured root."""
    path = Path(value)
    require(path.is_absolute() and '..' not in path.parts and path.parent != path
            and not path.as_posix().startswith('//'))
    for entry in (*reversed(path.parents), path):
        if sys.platform == 'darwin' and entry in (Path('/tmp'), Path('/var')):
            require(entry.resolve() == Path('/private') / entry.name)
            continue
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        require(stat.S_ISDIR(info.st_mode) and
                not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return path.resolve()


def scope(config, row):
    account = config.get('source_account', 'default')
    accounts = config.get('join_history_accounts')
    require(isinstance(accounts, dict))
    options = accounts.get(account)
    require(isinstance(options, dict) and isinstance(config.get('resource_roots'), list)
            and options.get('resource_root') in config['resource_roots'])
    root = checked_root(options['resource_root'])
    require(row['talker'] == config['wechat_talker'] and row['talker'].endswith('@chatroom')
            and type(row['local_id']) is int and row['local_id'] > 0
            and type(row['create_time']) is int and 0 < row['create_time'] <= 4102444800)
    group = hashlib.md5(row['talker'].encode()).hexdigest()
    month = datetime.fromtimestamp(row['create_time']).strftime('%Y-%m')
    base = root if root.name == 'msg' else root / 'msg'
    return root, base / 'attach' / group / month, options


@contextmanager
def pinned(root, path, limit):
    """Never reopen a checked source by pathname for decoding or cloning."""
    require(safe_local(path, [root]))
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0)
    with ExitStack() as stack:
        if os.name == 'nt':
            fd = os.open(path, flags)
        else:
            directory = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            for part in path.relative_to(root).parts[:-1]:
                directory = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=directory)
        stream = stack.enter_context(os.fdopen(fd, 'rb'))
        def check():
            info = os.fstat(fd)
            require(os.path.samestat(before, info) and before.st_size == info.st_size
                    and before.st_mtime_ns == info.st_mtime_ns and safe_local(path, [root])
                    and os.path.samestat(info, path.lstat()))
            require(checked_root(root) == root)
        check()
        yield stream
        check()


def decode(data, options):
    key, xor = options.get('v2_key_hex'), options.get('v2_xor')
    require(data[:6] == V2 and data[14:15] in (b'\x00', b'\x01')
            and isinstance(key, str) and MD5.fullmatch(key) and type(xor) is int and 0 <= xor <= 255)
    return decode_frame(data, bytes.fromhex(key), xor)


def load(config, row, meta):
    root, base, options = scope(config, row)
    with pinned(root, base / 'History' / meta['name'], meta['size'] + 31) as source:
        data = source.read(meta['size'] + 32)
    return records(decode(data, options), meta, config)


def stage(config, row, meta, item, directory):
    root, base, options = scope(config, row)
    stage_root = checked_root(directory)
    for allowed in config['resource_roots']:
        resource = Path(allowed).resolve()
        require(not stage_root.is_relative_to(resource) and not resource.is_relative_to(stage_root))
    index, kind, media = item['index'], item['kind'], item['media']
    folder = stage_root / f"history-{config['binding_id']}-{row['local_id']}-{index}"
    require(checked_root(folder) == folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    rec = base / 'Rec' / f"{row['local_id']}_{meta['history']}"
    if kind == 'image':
        path = rec / 'Img' / str(index)
        target = folder / 'image'
    else:
        name = filename(media['name'])
        path = rec / 'F' / str(index) / name
        target = folder / name
    require(not target.is_symlink() and (not target.exists() or safe_local(target, [stage_root])))
    if not matches_file(target, media, roots=[stage_root]):
        try:
            with pinned(root, path, media['size'] + (31 if kind == 'image' else 0)) as source:
                if kind == 'image' and os.fstat(source.fileno()).st_size != media['size']:
                    data = decode(source.read(media['size'] + 32), options)
                    require(len(data) == media['size'] and hashlib.md5(data).hexdigest() == media['md5'])
                    media_stage.decoded(target, data)
                else:
                    media_stage.copy(source.fileno(), target, media['size'])
            require(matches_file(target, media, roots=[stage_root]))
        except Exception:
            if safe_local(target, [stage_root]):
                target.unlink(missing_ok=True)
            raise
    if kind == 'image':
        with pinned(stage_root, target, media['size']) as frozen:
            data = frozen.read(media['size'] + 1)
        if not (data.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF8', b'RIFF'))
                and verified_image(data)):
            target.unlink(missing_ok=True)
            raise ValueError('invalid_image')
    if kind == 'video' and not is_video(target):
        target.unlink(missing_ok=True)
        raise ValueError('invalid_video')
    return str(target)
