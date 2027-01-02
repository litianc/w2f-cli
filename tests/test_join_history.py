"""Only synthetic ordered_sync_v1 events, encrypted fixtures and a recording sink."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import hashlib
import html
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agents import history_cache, image_original, manage, media_retry, member_sync, storage
from agents import wechat_feishu_mirror as mirror
from integrations import media_stage, reader_sync, wda_reader, wx_cli_reader
from integrations.queue_wake import QueueWake
from tests.test_forward_image import IMAGE, SYMLINK_OK
from tests.test_image_resources import v2
from tests.test_member_sync import event
from tests.test_recovery import History
from tests.video_fixture import JPEG, MP4


PDF = b'%PDF-1.4\ntest fixture\n%%EOF'
TALKER = 'fixture@chatroom'
STAMP = 1715000000
HISTORY_ID = 'fixture_1'
INVITE = '$username$邀请$names$加入了群聊，并分享了聊天记录'


def digest(data):
    return hashlib.md5(data).hexdigest()


def item(kind='1', stamp=STAMP, name='甲', body='样本', content=None):
    media = (f'<datasize>{len(content)}</datasize><fullmd5>{digest(content)}</fullmd5>'
             if content else '')
    return (f'<dataitem datatype="{kind}"><sourcename>{name}</sourcename>'
            f'<sourcetime>{stamp}</sourcetime><datatitle>{html.escape(body)}</datatitle>'
            f'{media}</dataitem>')


def package(items):
    record = f'<recordinfo><datalist count="{len(items)}">{"".join(items)}</datalist></recordinfo>'
    return f'<msg><appmsg><type>19</type><recorditem><![CDATA[{record}]]></recorditem></appmsg></msg>'.encode()


def system(data, count):
    return (f'<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>'
            f'<template>{INVITE}</template><link_list><link name="history">'
            f'<historyid>{HISTORY_ID}</historyid><md5>{digest(data)}</md5>'
            f'<filelength>{len(data)}</filelength><msgcount>{count}</msgcount>'
            '</link></link_list></content_template></sysmsgtemplate></sysmsg>')


FILE = item('8', body='sample.pdf', content=PDF)
PHOTO = item('2', content=IMAGE)
VIDEO = item('4', body='clip.mp4', content=MP4)


class JoinHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = self.root / 'account'
        self.base = self.account / 'msg' / 'attach' / digest(TALKER.encode()) / datetime.fromtimestamp(STAMP).strftime('%Y-%m')
        self.path = self.base / 'History' / HISTORY_ID
        self.path.parent.mkdir(parents=True)
        self.rec = self.base / 'Rec' / ('11_' + HISTORY_ID)
        self.key = os.urandom(16)
        self.options = dict(resource_root=str(self.account), v2_key_hex=self.key.hex(), v2_xor=81)
        self.config = dict(binding_id=1, wechat_talker=TALKER, source_account='demo',
                           feishu_chat_id='chat', lark_profile='fixture', initial_cursor=10,
                           wechat_reader='fake-reader', media_dir=str(self.root / 'stage'),
                           join_history_sync_enabled=True, resource_roots=[str(self.account)],
                           join_history_accounts={'demo': self.options}, join_history_auto_retry_delays=[3, 9])
        self.store = storage.MirrorStore(self.root / 'state.db')
        self.store.initialize(self.config)
        self.store.set_control(1, 'running')
        self.calls, self.uploads = [], []
        self.hook = None
        self.now = 1000
        timer = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=time.sleep)
        for module in (mirror, media_retry, image_original):
            self.mock(module, 'time', timer)
        self.mock(mirror, 'run_lark', self.send)
        self.mock(mirror, 'video_cover', self.cover)
        self.mock(mirror.subprocess, 'run', unittest.mock.Mock(side_effect=AssertionError('unexpected CLI')))
        self.mock(mirror.rpc, 'lookup', unittest.mock.Mock(side_effect=AssertionError('unexpected lookup')))
        self.mock(mirror.rpc, 'native', lambda cli, **kwargs: None)
        self.mock(mirror.urllib.request, 'urlopen', unittest.mock.Mock(side_effect=AssertionError('network')))
        self.fixture([item()])

    def mock(self, obj, name, value):
        mock = patch.object(obj, name, value)
        mock.start()
        self.addCleanup(mock.stop)

    def fixture(self, items):
        self.data = package(items)
        self.encrypted = v2(self.data, self.key)
        self.path.write_bytes(self.encrypted)
        self.row = dict(talker=TALKER, create_time=STAMP, server_id='105', local_id=11, local_type=10000,
                        kind_name='text', sender_wxid='outer', text=system(self.data, len(items)))

    def save(self, relative, data):
        path = self.rec / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def send(self, config, args):
        self.calls.append(args)
        if '--text' not in args:
            self.uploads.append((args[2], args[3], Path(args[4]).read_bytes()))
        if self.hook:
            self.hook(args)
        return {'data': {'message_id': 'om_' + str(len(self.calls))}}

    def cover(self, path):
        cover = path.with_suffix('.cover.jpg')
        cover.write_bytes(JPEG)
        return cover

    def jobs(self):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM media_jobs ORDER BY id')]

    def deliver(self, row=None):
        return mirror.recover_once(self.config, self.store, History([row or self.row]))

    def retry(self, seconds=0):
        self.now += seconds
        mirror.retry_media_jobs(self.config, self.store)

    def restart(self):
        self.store = storage.MirrorStore(self.root / 'state.db')
        self.store.initialize()

    def texts(self):
        return [args[4] for args in self.calls if '--text' in args]

    def assert_history_fallback(self, raw):
        with patch.object(history_cache, 'load', side_effect=AssertionError('unexpected cache access')):
            self.assertEqual(self.deliver(dict(self.row, text=raw)), 1)
        self.assertEqual(self.jobs(), [])
        self.assertEqual(len(self.calls), 1)
        self.assertIn('分享了聊天记录', self.texts()[0])
        self.assertNotIn('分享了成员', self.texts()[0])

    def test_disabled_history_link_falls_back_to_chat_record(self):
        self.config['join_history_sync_enabled'] = False
        raw = self.row['text'].replace('聊天记录', '$history$')
        self.assertIsNotNone(history_cache.metadata(dict(self.row, text=raw)))
        self.assert_history_fallback(raw)

    def test_incomplete_history_link_falls_back_to_chat_record(self):
        raw = self.row['text'].replace('聊天记录', '$history$').replace('<msgcount>1</msgcount>', '')
        self.assertIsNone(history_cache.metadata(dict(self.row, text=raw)))
        self.assert_history_fallback(raw)

    def test_link_titles_are_escaped_once_and_members_and_revoke_keep_their_roles(self):
        self.config['join_history_sync_enabled'] = False
        raw = ('<sysmsg type="sysmsgtemplate"><content_template>'
               '<template>$names$分享了$history$、$other$和$more$$revoke$</template><link_list>'
               '<link name="history"><title> A &amp; B &lt;at&gt; </title></link>'
               '<link name="other" type="link_history"><title><![CDATA[<b>摘要</b>]]></title></link>'
               '<link name="more"><title>更多 &amp; 说明</title></link>'
               '<link name="names"><title>忽略</title><memberlist><member><username>fixture</username>'
               '<nickname>甲</nickname></member></memberlist></link>'
               '<link name="revoke" type="link_revoke"><title>撤销</title></link>'
               '</link_list></content_template></sysmsg>')
        self.deliver(dict(self.row, text=raw))
        self.assertEqual(self.texts(), ['群事件：甲分享了A &amp; B &lt;at&gt;、&lt;b&gt;摘要&lt;/b&gt;和更多 &amp; 说明'])

    def test_unmatched_and_blank_history_placeholders(self):
        raw = ('<sysmsg type="sysmsgtemplate"><content_template>'
               '<template>$history$、$archive$、$names$$revoke$</template>'
               '<link_list><link name="archive" type="link_history"><title> </title></link></link_list>'
               '</content_template></sysmsg>')
        self.assertEqual(mirror.group_event_body(dict(self.row, text=raw), self.config, self.store),
                         '聊天记录、聊天记录、成员')

    def test_quoted_system_template_is_not_a_group_event(self):
        raw = ('<msg><appmsg><type>57</type><title>回复</title><refermsg><displayname>甲</displayname>'
               f'<content><![CDATA[{self.row["text"]}]]></content></refermsg></appmsg></msg>')
        quoted = dict(self.row, text=raw, local_type=49, sender='乙')
        with patch.object(mirror, 'group_event_body', side_effect=AssertionError('unexpected group event')):
            self.deliver(quoted)
        self.assertFalse(mirror.is_group_event(quoted))
        self.assertTrue(self.texts()[0].startswith('乙：回复'))
        self.assertIn('> 甲：', self.texts()[0])
        self.assertEqual(self.jobs(), [])

    def test_only_integer_system_type_or_legacy_absence_allows_group_rendering(self):
        self.assertTrue(mirror.is_group_event(self.row))
        self.assertTrue(mirror.is_group_event({k: v for k, v in self.row.items() if k != 'local_type'}))
        for typ in (1, 49, 0, None, '10000', 10000.0):
            with self.subTest(local_type=typ):
                self.assertFalse(mirror.is_group_event(dict(self.row, local_type=typ)))

    def test_real_adapter_fields_survive_worker_capture_and_replay(self):
        raw = self.row['text']
        wda = wda_reader.map_row(TALKER, dict(type=10000, content=raw, localId=11, createTime=STAMP), {})
        wx = wx_cli_reader.map_message((11, 'token', STAMP, '105'),
                                        dict(base_kind=10000, subtype=0, message_content=raw,
                                             talker=TALKER, kind_name='system'), dict(kind='system'))
        reader = SimpleNamespace(visible_message_content=lambda content, *a: content,
                                 decode_message_content=lambda r: r['message_content'],
                                 time_iso=str, message_kind=lambda *args: 'system')
        rows = {}
        reader_sync.merge_row(reader, SimpleNamespace(self_username='self'), TALKER, {},
                              dict(local_type=10000, local_id=11, create_time=STAMP, message_content=raw), rows)
        for row in (wda, wx, rows[11]):
            self.assertEqual(row['local_type'], 10000)
            self.assertEqual(history_cache.metadata(row)['md5'], digest(self.data))
        self.deliver(rows[11])
        self.assertEqual(len(self.calls), 1)
        self.assertIn('甲：样本', self.texts()[0])
        saved = self.store.message(TALKER + ':11', 1)
        self.assertEqual(json.loads(saved['payload_json'])['local_type'], 10000)
        self.assertEqual(self.store.get_cursor(), 11)
        with self.store.connect() as db:
            self.assertNotIn(self.key.hex(), '\n'.join(db.iterdump()))

    def test_pasted_xml_ordinary_events_and_untrusted_types_never_load(self):
        for typ in (1, '10000', None, 10000.0):
            self.assertIsNone(history_cache.metadata(dict(self.row, local_type=typ)))
        self.assertFalse(mirror.is_group_event(dict(self.row, local_type=1)))
        self.assertEqual(member_sync.affected_members(self.row), [])
        self.assertEqual(member_sync.affected_members(event()), [('wx_target', 'add')])
        self.assertEqual(member_sync.affected_members(event(operation='remove')), [('wx_target', 'remove')])
        self.assertIsNone(history_cache.metadata(event()))
        with patch.object(history_cache, 'load', side_effect=AssertionError):
            self.deliver(dict(self.row, local_type=1))
            self.deliver(dict(self.row, local_id=12, text=self.row['text'].replace(INVITE, '分享了聊天记录')))
            self.deliver(dict(self.row, local_id=13, text='[系统消息]'))
            self.config.pop('join_history_sync_enabled')
            self.deliver(dict(self.row, local_id=14))
        self.assertEqual(self.jobs(), [])
        self.assertFalse(any('样本' in t for t in self.texts()))

    def test_metadata_scope_and_xml_limits(self):
        raw = self.row['text']
        for bad in (raw.replace(HISTORY_ID, '/absolute'), raw.replace(HISTORY_ID, '../bad'),
                    raw.replace(HISTORY_ID, 'a\\b'), raw.replace(HISTORY_ID, 'D:escape'),
                    raw.replace('<md5>', '<md5>a'), raw.replace('filelength', 'unknown'),
                    raw.replace('<msgcount>1', '<msgcount>501'), raw.replace('<msgcount>1', '<msgcount>0'),
                    raw.replace('<md5>', '<md5>bad</md5><md5>'), raw.replace(INVITE, '邀请'),
                    raw.replace('<historyid>', '<filename>/absolute</filename><historyid>'),
                    '<!DOCTYPE sysmsg>' + raw, raw + ' '*65536):
            self.assertIsNone(history_cache.metadata(dict(self.row, text=bad)))
        with self.assertRaises(ValueError):
            history_cache.xml('<a>'*30 + '</a>'*30)
        self.config['resource_roots'] = [str(self.root)]
        self.deliver()
        self.assertIn('暂不可用', self.texts()[0])

    def test_all_items_validated_before_first_send(self):
        for bad in (item(stamp=0), item(name=''), FILE.replace('sample.pdf', '../escape'),
                    FILE.replace('sample.pdf', 'C:escape'), FILE.replace('datasize', 'missing'),
                    FILE.replace(digest(PDF), 'bad'), PHOTO.replace('fullmd5', 'bad')):
            data = package([item(), bad])
            with self.assertRaises(ValueError):
                history_cache.records(data, dict(size=len(data), md5=digest(data), count=2),
                                      dict(join_history_max_items=1, join_history_types=['text']))
        self.fixture([item(), item(stamp=0)])
        self.deliver()
        self.assertEqual(len(self.calls), 1)
        self.assertIn('暂不可用', self.texts()[0])
        self.assertEqual(self.jobs(), [])

    def test_corrupt_truncated_oversize_wrong_key_and_missing_history(self):
        with patch('agents.media_images._macos_candidates', side_effect=AssertionError):
            for i, bad in enumerate((self.encrypted[:-1], self.encrypted + b'x', self.data,
                                     self.encrypted[:-1]+bytes([self.encrypted[-1]^1]),
                                     self.encrypted[:14]+b'\x02'+self.encrypted[15:], b'x'*5000)):
                self.path.write_bytes(bad)
                self.deliver(dict(self.row, local_id=11+i))
            self.path.write_bytes(self.encrypted)
            for i, (tag, value) in enumerate((('md5', '0'*32), ('msgcount', '2'),
                                                ('filelength', str(len(self.data)+1)))):
                raw = self.row['text']
                changed = raw.split('<'+tag+'>')[0] + '<'+tag+'>'+value+'</'+tag+'>'+raw.split('</'+tag+'>')[1]
                self.deliver(dict(self.row, local_id=21+i, text=changed))
            self.options['v2_key_hex'] = os.urandom(16).hex()
            self.deliver(dict(self.row, local_id=24))
            del self.options['v2_key_hex']
            self.deliver(dict(self.row, local_id=25))
            self.path.unlink()
            self.deliver(dict(self.row, local_id=26))
        self.assertEqual(len(self.calls), 12)
        self.assertTrue(all('暂不可用' in t for t in self.texts()))

    def test_order_ties_direct_local_media_and_cleanup(self):
        self.fixture([item(stamp=STAMP+5, name='乙'), FILE, PHOTO, VIDEO, item(stamp=STAMP-5, name='丙')])
        files = [self.save('F/1/sample.pdf', PDF), self.save('Img/2', IMAGE), self.save('F/3/clip.mp4', MP4)]
        self.deliver()
        self.assertEqual(len(self.calls), 8)
        self.assertIn('丙：样本', self.texts()[0])
        self.assertIn(datetime.fromtimestamp(STAMP-5).strftime('%Y-%m-%d %H:%M:%S'), self.texts()[0])
        self.assertIn('乙：样本', self.texts()[-1])
        self.assertEqual(self.uploads, [('om_2', '--file', PDF), ('om_4', '--image', IMAGE), ('om_6', '--video', MP4)])
        self.assertFalse(any('等待补发' in t for t in self.texts()))
        self.assertEqual([p.read_bytes() for p in files], [PDF, IMAGE, MP4])
        self.assertEqual(self.path.read_bytes(), self.encrypted)
        self.assertTrue(all(j['state'] == 'uploaded' and not Path(j['staging_path']).exists() for j in self.jobs()))
        self.assertFalse(any(p.is_file() for p in (self.root/'stage').rglob('*')))
        self.assertEqual(len({args[-1] for args in self.calls}), 8)

    def test_filter_and_limit_do_not_renumber(self):
        self.fixture([item(), PHOTO, FILE, FILE])
        self.config.update(join_history_types=['file'], join_history_max_items=1)
        self.save('F/2/sample.pdf', PDF)
        self.deliver()
        self.assertEqual(self.uploads, [('om_1', '--file', PDF)])
        self.assertTrue(self.jobs()[0]['source_ref'].endswith('-2'))
        self.assertEqual(len(self.calls), 2)

    def test_delayed_files_deadlines_and_targeted_probe(self):
        self.fixture([FILE, PHOTO])
        self.deliver()
        self.assertEqual([j['parent_id'] for j in self.jobs()], ['om_1', 'om_2'])
        self.assertTrue(all('等待补发' in text for text in self.texts()))
        self.path.unlink()
        file = self.save('F/0/sample.pdf', PDF)
        with patch.object(history_cache, 'stage', wraps=history_cache.stage) as stage:
            self.retry(2)
            self.assertEqual(stage.call_count, 0)
            self.retry(1)
            self.assertEqual(stage.call_count, 2)
            self.assertEqual(self.jobs()[1]['next_attempt_at'], 1012)
            image = self.save('Img/1', v2(IMAGE, self.key))
            self.restart()
            self.retry(8)
            self.assertEqual(stage.call_count, 2)
            self.retry(1)
            self.retry(100)
            self.assertEqual(stage.call_count, 3)
        self.assertEqual(self.uploads, [('om_1', '--file', PDF), ('om_2', '--image', IMAGE)])
        self.assertEqual([file.read_bytes(), image.read_bytes()], [PDF, v2(IMAGE, self.key)])
        self.assertEqual(self.store.message_state(TALKER+':11'), 'sent')

    def test_bad_rec_and_disguised_video_are_never_uploaded(self):
        self.fixture([FILE, PHOTO, item('4', body='fake.mp4', content=JPEG)])
        self.save('F/0/sample.pdf', b'x'*len(PDF))
        self.save('Img/1', IMAGE[:-1])
        self.save('F/2/fake.mp4', JPEG)
        self.deliver()
        self.retry(3)
        self.retry(9)
        self.assertEqual(self.uploads, [])
        self.assertEqual([j['state'] for j in self.jobs()], ['manual']*3)
        self.assertEqual(image_original.next_retry_delay(self.store, 1), float('inf'))
        self.save('F/0/sample.pdf', PDF)
        manager = manage.Manager(self.store, self.root / 'config.json')
        manager.post('media-failures', {'op': 'retry', 'id': self.jobs()[0]['id']})
        self.retry()
        self.assertEqual(self.uploads, [('om_1', '--file', PDF)])

    def test_links_and_replacement_do_not_escape(self):
        if SYMLINK_OK:
            outside = self.root/'outside'
            self.path.parent.rename(outside)
            self.path.parent.symlink_to(outside, target_is_directory=True)
            self.deliver()
            self.assertIn('暂不可用', self.texts()[0])
            self.path.parent.unlink()
            outside.rename(self.path.parent)
        self.fixture([FILE])
        source = self.save('F/0/sample.pdf', PDF)
        if SYMLINK_OK:
            target = self.root / 'copy'
            source.rename(target)
            source.symlink_to(target)
            with self.assertRaises(ValueError):
                history_cache.stage(self.config, self.row, history_cache.metadata(self.row),
                                    dict(index=0, kind='file', media=dict(name='sample.pdf', md5=digest(PDF),
                                                                        size=len(PDF))), self.root/'stage')
            source.unlink()
            target.rename(source)
        copy = media_stage.copy
        def swap(*args):
            copy(*args)
            source.rename(self.root/'moved')
            source.write_bytes(PDF)
        with patch.object(media_stage, 'copy', side_effect=swap):
            meta = history_cache.metadata(self.row)
            with self.assertRaises((OSError, ValueError)):
                history_cache.stage(self.config, self.row, meta, history_cache.load(self.config, self.row, meta)[0],
                                    self.root/'stage')
        self.assertEqual(self.uploads, [])

    def test_restart_resumes_frozen_plan_and_duplicate_history_is_suppressed(self):
        self.fixture([item(), item(name='乙'), item(name='丙')])
        def interrupt(args):
            if len(self.calls) == 2:
                raise mirror.CliError('rejected')
        self.hook = interrupt
        with self.assertRaises(mirror.CliError):
            self.deliver()
        self.path.unlink()
        self.restart()
        self.config['join_history_max_items'] = 1
        self.deliver()
        self.deliver(dict(self.row, local_id=12))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[1][-1], self.calls[2][-1])
        self.assertIn('丙', self.texts()[-1])

    def test_receipt_before_job_recovers_and_lost_media_ack_is_quarantined(self):
        self.fixture([FILE])
        with patch.object(media_retry, 'register', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.deliver()
        self.restart()
        self.save('F/0/sample.pdf', PDF)
        self.deliver()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.jobs()[0]['parent_id'], 'om_1')
        self.hook = lambda args: (_ for _ in ()).throw(mirror.CliError('lost', uncertain=True))
        self.retry(3)
        self.restart()
        self.retry(100)
        self.assertEqual(len(self.calls), 2)
        job = self.jobs()[0]
        self.assertEqual(job['state'], 'delivery_unknown')
        self.assertEqual(Path(job['staging_path']).read_bytes(), PDF)
        self.assertTrue(self.store.status(1)['delivery_unknown'])

    def test_missing_text_ack_blocks_replay_even_inside_uuid_window(self):
        self.hook = lambda args: (_ for _ in ()).throw(TimeoutError('private detail'))
        for _ in range(2):
            with self.assertRaises(mirror.DeliveryUncertain):
                self.deliver()
            self.restart()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.get_cursor(), 10)
        self.assertTrue(self.store.status(1)['delivery_unknown'])
        self.assertNotIn('private detail', str(self.store.uncertain_deliveries()))

    def test_concurrent_initial_deliveries_and_separate_bindings(self):
        self.fixture([FILE])
        self.save('F/0/sample.pdf', PDF)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: mirror.send_row(self.config, self.row, {}, self.store), range(2)))
        self.assertEqual(len(self.calls), 2)
        with self.store.connect() as db:
            db.execute("UPDATE bindings SET archived=1 WHERE id=1")
        binding = self.store.create_binding(dict(self.config, feishu_chat_id='chat-two',
                                                 wechat_chat_name='room', feishu_chat_name='target',
                                                 lark_app_id='fixture'))
        mirror.send_row(dict(self.config, binding_id=binding['id'], feishu_chat_id='chat-two'),
                        self.row, {}, self.store)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len({args[-1] for args in self.calls}), 4)

    def test_empty_queue_and_commit_wake(self):
        self.fixture([FILE])
        self.assertEqual(image_original.next_retry_delay(self.store, 1), float('inf'))
        with closing(QueueWake(self.store)) as wake:
            worker = threading.Timer(.05, self.deliver)
            worker.start()
            try:
                self.assertTrue(wake.wait_change(3))
            finally:
                worker.join()
        self.assertEqual(image_original.next_retry_delay(self.store, 1), 3)
        self.save('F/0/sample.pdf', PDF)
        self.retry(3)
        self.assertEqual(image_original.next_retry_delay(self.store, 1), float('inf'))
        self.assertEqual(self.uploads, [('om_1', '--file', PDF)])

    def test_direct_unknown_receipt_requires_manager_and_retains_other_snapshot(self):
        self.fixture([FILE, PHOTO])
        pdf = self.save('F/0/sample.pdf', PDF)
        self.save('Img/1', IMAGE)
        def lose(args):
            if '--text' not in args:
                raise mirror.CliError('ack lost', uncertain=True)
        self.hook = lose
        self.deliver()
        self.restart()
        self.retry(900000)
        mirror.expire_failed_media(self.config, self.store)
        first, second = self.jobs()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([first['state'], second['state']], ['delivery_unknown']*2)
        config_path = self.root / 'config.json'
        manage.write_runtime_config(self.config, config_path)
        manager = manage.Manager(self.store, config_path)
        self.assertNotIn(self.key.hex(), str(manager.get('setup')))
        with self.assertRaises(ValueError):
            manager.post('media-failures', {'op': 'retry', 'id': first['id']})
        verified = dict(chat_id='chat', message_id='om_verified', sender=dict(id='fixture'))
        with patch.object(manage, 'run_cli', return_value=[verified]):
            manager.post('uncertain', dict(op='receipt', confirm=True, remote_id='om_verified',
                                           message_id=first['message_id'], part=media_retry.part_for(first['source_ref'])))
        self.assertFalse(Path(first['staging_path']).exists())
        self.assertEqual(Path(second['staging_path']).read_bytes(), IMAGE)
        self.assertEqual(pdf.read_bytes(), PDF)
        self.assertEqual([job['state'] for job in self.jobs()], ['uploaded', 'delivery_unknown'])

    def test_shared_reference_survives_and_ack_before_cleanup_replays_without_cli(self):
        self.fixture([FILE])
        self.save('F/0/sample.pdf', PDF)
        def reference(args):
            if '--file' in args:
                self.store.add_media_job(self.jobs()[0]['message_id'], 'file', 'shared', args[4], 'manual')
        self.hook = reference
        with patch.object(media_retry, 'finish', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.deliver()
        self.restart()
        self.deliver()
        self.retry(100)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.jobs()[0]['state'], 'uploaded')
        self.assertEqual(Path(self.jobs()[0]['staging_path']).read_bytes(), PDF)

    def test_staged_swap_after_payload_prepare_is_not_sent(self):
        self.fixture([FILE])
        pdf = self.save('F/0/sample.pdf', PDF)
        prepare = self.store.prepare_delivery
        def replace(mid, part, payload, key):
            result = prepare(mid, part, payload, key)
            if '--file' in payload:
                Path(payload[4]).write_bytes(b'X' * len(PDF))
            return result
        with patch.object(self.store, 'prepare_delivery', side_effect=replace):
            self.deliver()
        self.assertEqual(self.uploads, [])
        self.assertEqual(pdf.read_bytes(), PDF)
        self.retry(3)
        self.assertEqual(self.uploads, [('om_1', '--file', PDF)])

    def test_per_account_root_and_disabled_retry(self):
        self.fixture([FILE])
        self.config['resource_roots'].append(str(self.root / 'other'))
        self.options['resource_root'] = str(self.root / 'other')
        self.deliver()
        self.assertIn('暂不可用', self.texts()[0])
        self.options['resource_root'] = str(self.account)
        self.deliver(dict(self.row, local_id=12))
        self.config['join_history_auto_retry_enabled'] = False
        with patch.object(history_cache, 'stage', side_effect=AssertionError):
            self.retry(3)
        self.assertEqual(self.jobs()[0]['state'], 'manual')
        self.assertEqual(self.uploads, [])

    def test_history_and_rec_directory_links_including_windows_junctions(self):
        def link(directory, outside):
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(outside), str(directory))
            else:
                directory.symlink_to(outside, target_is_directory=True)
        self.fixture([FILE])
        actual = self.root / 'other'
        self.path.parent.rename(actual)
        link(self.path.parent, actual)
        self.deliver()
        self.assertIn('暂不可用', self.texts()[0])
        if os.name == 'nt':
            self.path.parent.rmdir()
        else:
            self.path.parent.unlink()
        actual.rename(self.path.parent)
        self.save('F/0/sample.pdf', PDF)
        link(self.base/'Rec'/('12_'+HISTORY_ID), self.rec)
        self.deliver(dict(self.row, local_id=12))
        self.assertEqual(self.uploads, [])
        self.assertIn('等待补发', self.texts()[1])

    def test_replacement_while_reading_history(self):
        original = history_cache.os.fstat
        def replace(fd):
            info = original(fd)
            if info.st_size == len(self.encrypted) and not (self.root/'moved').exists():
                self.path.rename(self.root/'moved')
                self.path.write_bytes(self.encrypted)
            return info
        with patch.object(history_cache.os, 'fstat', side_effect=replace):
            self.deliver()
        self.assertIn('暂不可用', self.texts()[0])
        self.assertEqual(self.jobs(), [])

    def test_local_only_switches_and_explicit_keys(self):
        self.fixture([FILE, PHOTO])
        self.save('F/0/sample.pdf', PDF)
        self.config.update(media_auto_retry_enabled=False, macos_image_key_derivation=True)
        with patch('agents.media_images._macos_candidates', side_effect=AssertionError):
            self.deliver()
        self.assertEqual(self.uploads, [('om_1', '--file', PDF)])
        self.assertEqual([job['state'] for job in self.jobs()], ['uploaded', 'manual'])
        self.assertEqual(image_original.next_retry_delay(self.store, 1), float('inf'))
