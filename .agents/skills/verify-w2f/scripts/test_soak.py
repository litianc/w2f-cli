"""Observation plans fail before touching an unauthorized runtime or source."""
import copy
from pathlib import Path
import tempfile
import time
import json
import os
import sys
from unittest.mock import Mock
import unittest
from unittest.mock import patch
import uuid

import soak


class ObservationScope(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.runtime=self.root/'.v040-live';self.runtime.mkdir()
        self.plan=dict(anchor_config=str(self.runtime/'config.json'),anchor_state=str(self.runtime/'m4'),
            client_state=str(self.runtime/'m4/client'),device_id=str(uuid.uuid4()),source_account='synthetic-account',
            profile='synthetic-receiver',expected_receiver='ou_synthetic',groups=[dict(name='source-a',
            binding_id=str(uuid.uuid4()),stream_id=str(uuid.uuid4()),talker='synthetic-a@chatroom')])

    def test_authorized_explicit_plan_and_duplicate_sources(self):
        with patch.object(soak,'ROOT',self.root):
            soak.validate(self.plan)
            for key in ('binding_id','stream_id','talker'):
                plan=copy.deepcopy(self.plan);second=dict(name='source-b',binding_id=str(uuid.uuid4()),
                    stream_id=str(uuid.uuid4()),talker='synthetic-b@chatroom');second[key]=plan['groups'][0][key]
                plan['groups'].append(second)
                with self.subTest(key=key),self.assertRaises(ValueError):soak.validate(plan)

    def test_main_or_other_checkout_paths_and_symlinks_are_rejected(self):
        with patch.object(soak,'ROOT',self.root):
            for key in ('anchor_config','anchor_state','client_state'):
                plan=copy.deepcopy(self.plan);plan[key]=str(self.root/'main/state')
                with self.subTest(key=key),self.assertRaises(ValueError):soak.validate(plan)
            link=self.runtime/'alias';link.symlink_to(self.runtime/'m4')
            self.plan['client_state']=str(link)
            with self.assertRaises(ValueError):soak.validate(self.plan)


class SenderPause(unittest.TestCase):
    def observation(self,reason):
        from unittest.mock import Mock
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        observed=object.__new__(soak.Observation)
        observed.state=Path(temp.name);observed.deadline=time.time()+10
        observed.source={};observed.master=None
        observed.plan=dict(device_id='device',source_account='account',
            groups=[dict(name='source',stream_id='stream',talker='source@chatroom')])
        observed.report=dict(cycles=0);observed.connect=Mock();observed.arm_guard=Mock()
        observed.checkpoint=Mock();observed.samples=Mock()
        observed.local_snapshot=Mock(return_value=[dict(name='source')])
        observed.operator=Mock()
        observed.operator.client.return_value=dict(device_id='device',source_account='account',
            pending_count=0,quarantined_count=0,recovery_required=False,
            streams=[dict(id='stream',talker='source@chatroom')])
        paused=[dict(delivery_enabled=False,pause_reason=reason,jobs={'failed':1},samples=[])]
        observed.control=Mock(return_value=paused)
        return observed

    def test_sender_pause_stops_before_another_collection_and_retains_reason(self):
        for reason in ('invalid_credentials','unknown_expired','manual'):
            with self.subTest(reason=reason):
                observed=self.observation(reason);report=observed.run()
                self.assertEqual(report['phase'],'failed')
                self.assertEqual(report['failure_reason'],'sender_paused')
                self.assertEqual(report['sender_pauses'],[dict(name='source',pause_reason=reason)])
                self.assertTrue(report['delivery_paused'])
                self.assertEqual(report['groups'][0]['pause_reason'],reason)
                self.assertFalse(report['groups'][0]['delivery_enabled'])
                observed.operator.client.assert_called_once_with('status')

    def test_expiry_pause_ends_normally_and_remains_visible(self):
        observed=self.observation('observation_finished')
        observed.deadline=time.time()-1;report=observed.run()
        self.assertEqual(report['phase'],'completed')
        self.assertNotIn('failure_reason',report)
        self.assertTrue(report['delivery_paused'])
        self.assertEqual(report['groups'][0]['pause_reason'],'observation_finished')


class MultiGroupBudget(unittest.TestCase):
    def test_six_valid_slow_reader_calls_do_not_abort_the_window(self):
        # Scale the outer 60-second budget to one second; each valid reader
        # response takes .22 seconds. This reproduces the aggregate timeout
        # without waiting ninety seconds or touching a real runtime.
        import live
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        root=Path(temp.name).resolve();reader=root/'reader';flag=root/'new-data'
        reader.write_text(f'#!{sys.executable}\n'+'''import json,sys,time
from pathlib import Path
talker=sys.argv[sys.argv.index('--talker')+1]
new=Path('''+repr(str(flag))+''').exists()
if new:time.sleep(.22)
base=int(sys.argv[sys.argv.index('--after-local-id')+1])
rows=[dict(talker=talker,local_id=1,create_time=1,local_type=1,kind_name='text',text='synthetic')]
print(json.dumps(dict(ok=True,data=dict(contract='ordered_sync_v1',through_local_id=int(new),
 messages=rows if new and not base else [],has_more=False))))
''');reader.chmod(0o700)
        operator=object.__new__(live.Live);operator.client_state=root/'client'
        operator.client('init','--reader',str(reader),'--account','account')
        groups=[]
        for i in range(6):
            talker='synthetic-'+str(i);s=operator.client('enable','--talker',talker)
            groups.append(dict(name=talker,talker=talker,stream_id=s['id']))
        identity=operator.client('status');flag.touch()
        observed=object.__new__(soak.Observation);observed.state=root
        observed.deadline=time.time()+600;observed.source={};observed.master=None
        observed.plan=dict(device_id=identity['device_id'],source_account='account',groups=groups)
        observed.report=dict(cycles=0);observed.connect=Mock();observed.arm_guard=Mock()
        observed.checkpoint=Mock();observed.samples=Mock();operator.doctor=Mock();operator.lock=Mock()
        observed.operator=operator
        observed.local_snapshot=lambda:[dict(name=g['name']) for g in groups]
        def control(operation):
            return [dict(delivery_enabled=operation!='pause',pause_reason=None,jobs={},samples=[]) for g in groups]
        observed.control=control
        actual_client=operator.client
        def client(*args,**kwargs):
            if args[0]=='upload':
                (root/'stop.requested').touch();return actual_client('status')
            return actual_client(*args,**kwargs)
        operator.client=client
        actual_run=live.bounded_run
        def scaled(args,**kwargs):
            if 'collect' in args:kwargs['timeout']=kwargs.get('timeout',60)/60
            return actual_run(args,**kwargs)
        with patch.object(live,'bounded_run',scaled):report=observed.run()
        self.assertEqual(report['phase'],'completed',report)
        self.assertEqual(operator.client('status')['pending_count'],6)


if __name__=='__main__':unittest.main()
