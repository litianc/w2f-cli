"""Observation plans fail before touching an unauthorized runtime or source."""
import copy
from pathlib import Path
import tempfile
import time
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


if __name__=='__main__':unittest.main()
