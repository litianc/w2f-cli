"""Observation plans fail before touching an unauthorized runtime or source."""
import copy
from pathlib import Path
import tempfile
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


if __name__=='__main__':unittest.main()
