"""Mirror one verified history as durable, independently receipted items."""
from datetime import datetime
import hashlib
import json
import xml.etree.ElementTree as ET

from agents import history_cache as cache, media_retry
from agents.forward_media import upload_args
from w2f_protocol.text import attributed_text


INVALID = (ValueError, TypeError, OSError, OverflowError, ET.ParseError, RuntimeError)
WAIT = '尚未就绪，等待补发'


def identity(meta):
    return hashlib.sha256(meta['history'].encode()).hexdigest()


def plan_key(message, meta):
    return f"join-history:{message['binding_id']}:{identity(meta)}"


def reference(meta, item):
    return f"join-history:{identity(meta)}-{item['index']}"


def matches_binding(store, config, message, row):
    binding = store.get_worker_state(message['binding_id'])
    return (binding and binding['source_account'] == message['source_account'] == config.get('source_account', 'default')
            and binding['wechat_talker'] == config['wechat_talker'] == row['talker']
            and binding['feishu_chat_id'] == config['feishu_chat_id'])


def attachment(mirror, config, store, message, row, job):
    """A retry reads the frozen item, never reopens History or searches Rec."""
    meta = cache.metadata(row)
    if (not meta or config.get('join_history_sync_enabled') is not True
            or not matches_binding(store, config, message, row)):
        raise ValueError('共享历史不可用')
    plan = store.setting(plan_key(message, meta))
    if not plan or plan['owner'] != message['id'] or plan['meta'] != meta:
        raise ValueError('共享历史身份不符')
    item = next((i for i in plan['items'] if reference(meta, i) == job['source_ref']), None)
    if not item or item['kind'] != job['media_type']:
        raise ValueError('共享历史附件身份不符')
    try:
        path = cache.stage(config, row, meta, item, row['media_dir'])
    except INVALID:
        raise mirror.CliError('resource_missing: 共享历史附件尚未就绪') from None
    return upload_args(mirror, item['kind'], path), dict(item['media'], history=True), False


def send_item(mirror, config, store, message, row, meta, item):
    ref = reference(meta, item)
    part = media_retry.part_for(ref)
    stamp = datetime.fromtimestamp(item['time']).strftime('%Y-%m-%d %H:%M:%S')
    name = f"[共享历史 {stamp}] {item['sender']}"
    target = ['+messages-send', '--chat-id', config['feishu_chat_id']]

    def send(suffix, text):
        result = mirror.send_part(config, store, message, part + suffix, target + ['--text', text])
        return result['data']['message_id']

    if item['kind'] == 'text':
        for index, text in enumerate(attributed_text(name, item['body'])):
            remote = send(f'-text-{index}', text)
        return remote

    def get_job():
        with store.connect() as db:
            found = db.execute('SELECT * FROM media_jobs WHERE message_id=? AND source_ref=?',
                               (message['id'], ref)).fetchone()
            return dict(found) if found else None

    job = get_job()
    if not job:
        # Replay an ACK even if the attachment has appeared in the meantime.
        # Registration must commit before this source message can leave pending.
        fallback = store.delivery(message['id'], part + '-fallback')
        ready = None
        if not fallback:
            try:
                ready = cache.stage(config, row, meta, item, config.get('media_dir') or mirror.MEDIA_DIR)
            except INVALID:
                pass
        caption = store.delivery(message['id'], part + '-caption')
        if caption or fallback:
            text = json.loads((caption or fallback)['payload_json'])[-1]
        else:
            label = {'image': '图片', 'video': '视频', 'file': '文件'}[item['kind']]
            if item['media'].get('name'):
                label += ' ' + item['media']['name']
            if not ready:
                label += '，' + WAIT
            text = f'{name}：[{label}]'
        remote = send('-caption' if caption or ready else '-fallback', text)
        media_retry.register(store, config, message['id'], item['kind'], ref, remote,
                             None if ready else '共享历史附件尚未就绪', ready_path=ready)
        job = get_job()
    if job['state'] in ('auto', 'processing') and job['attempts'] == 0 and job['staging_path']:
        media_retry.attempt(mirror, config, store, job)
    return job['parent_id']


def deliver(mirror, config, store, message):
    row = json.loads(message['payload_json'])
    meta = cache.metadata(row)
    if not meta:
        return False
    bid = message['binding_id']
    key = message['wechat_message_key']
    plan_id = plan_key(message, meta)
    if config.get('join_history_sync_enabled') is not True:
        prior = store.setting(plan_id)
        if (prior and prior['owner'] == message['id']) or store.delivery(message['id'], 'history-unavailable'):
            raise mirror.DeliveryUncertain('共享历史同步已暂停，请核对未完成的投递')
        return False
    # Use the retry lock as well as the normal Worker lock: a concurrent manual
    # retry must not race initial upload or the rebuilding of an interrupted job.
    with mirror.worker_lock(store, bid).with_suffix('.media.lock').open('a') as lock:
        mirror._lock_exclusive(lock, blocking=True)
        message = store.message(key, bid)
        if message['state'] in ('sent', 'placeholder'):
            return True
        mirror.check_control(config, store)
        plan = store.setting(plan_id)
        unavailable = store.delivery(message['id'], 'history-unavailable')
        if not matches_binding(store, config, message, row):
            raise ValueError('共享历史绑定不匹配')
        if not plan and not unavailable:
            try:
                items = cache.load(config, row, meta)
            except INVALID:
                items = None
            if items is not None:
                plan = dict(owner=message['id'], meta=meta, items=items)
                store.save_setting(plan_id, plan)
        remote = None
        state = 'sent'
        try:
            if not plan or unavailable or plan['meta'] != meta:
                target = ['+messages-send', '--chat-id', config['feishu_chat_id']]
                result = mirror.send_part(config, store, message, 'history-unavailable',
                                          target + ['--text', '[入群共享历史暂不可用，未通过本地完整性校验]'])
                remote = result['data']['message_id']
                state = 'placeholder'
            elif plan['owner'] == message['id']:
                for item in plan['items']:
                    mirror.check_control(config, store)
                    remote = send_item(mirror, config, store, message, row, meta, item)
                with store.connect() as db:
                    if db.execute("SELECT 1 FROM media_jobs WHERE message_id=? AND state!='uploaded'",
                                  (message['id'],)).fetchone():
                        state = 'placeholder'
        except mirror.ControlChanged:
            raise
        except Exception:
            store.mark_message(key, 'failed', binding_id=bid, error='共享历史发送暂停')
            with store.connect() as db:
                unknown = db.execute("""SELECT 1 FROM deliveries WHERE message_id=?
                                        AND state IN ('sending','uncertain')""", (message['id'],)).fetchone()
            if unknown:
                raise mirror.DeliveryUncertain('共享历史回执待核对') from None
            raise mirror.CliError('共享历史发送暂停') from None
        store.mark_message(key, state, binding_id=bid, sender_name='共享历史', feishu_message_id=remote)
    return True
