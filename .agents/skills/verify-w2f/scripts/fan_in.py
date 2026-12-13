#!/usr/bin/env python3
"""Two source groups on one client feed one Feishu target; no real accounts."""
import json
import os
from pathlib import Path
import sys
import uuid

import control
import delivery
import e2e
import message_fixture as source


def provision(run, data):
    runtime=run/'runtime'
    sources={}
    for name in ('a','b'):
        path=runtime/('group-'+name+'.sqlite3')
        source.initialize(path)
        source.inject(path,'启用前的历史文本，不应上传')
        sources['verify-group-'+name+'@chatroom']=str(path)
    reader=runtime/'multi-group-reader'
    reader.write_text(f'''#!{sys.executable}
import json,os,sys
assert os.environ.get('W2F_E2E_GUARD_ACTIVE')=='1'
sys.path.insert(0,{str(Path(__file__).parent)!r})
import message_fixture as source
paths={sources!r}
args=sys.argv[1:]
index=args.index('--talker')+1
talker=args[index]
assert talker in paths
args[index]=source.TALKER
with source.connect(paths[talker]) as db:
    page=source.read_page(db,args)
for row in page['data']['messages']:
    row['talker']=talker
print(json.dumps(page,ensure_ascii=False))
''')
    reader.chmod(0o700)
    state=runtime/'multi-group-client'
    identity=e2e.client(run,data,state,'init','--reader',str(reader),'--account','verify-fan-in')
    bindings=[]
    for talker in sources:
        stream=e2e.client(run,data,state,'enable','--talker',talker)
        assert stream['read_cursor']==1
        bindings.append(dict(id=str(uuid.uuid4()),stream_id=stream['id'],talker=talker))
    spec=dict(user_id=str(uuid.uuid4()),device_id=identity['device_id'],source_account='verify-fan-in',bindings=bindings)
    remote='/tmp/fan-in-credentials.json'
    e2e.command(run,data,'exec','-T','app','python','-m','cloud.manage','provision',
        '--spec-file','-','--credentials-file',remote,stdin=json.dumps(spec))
    raw=e2e.command(run,data,'exec','-T','app','python','-c',
        'from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())',remote)
    credentials=runtime/'device.json'
    with os.fdopen(os.open(credentials,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w') as out:
        out.write(raw)
    e2e.command(run,data,'exec','-T','app','rm',remote)
    e2e.connect(run,data,state,credentials,data['url'])
    return dict(state=state,sources=sources,spec=spec,credentials=json.loads(raw),
                app_id='cli_verify_fan_in',chat='oc_verify_fan_in')


def drive(run, data):
    control.compose(run,data,'stop','sender')
    e2e.prepare_guard(run,data)
    device=provision(run,data)
    bindings=device['spec']['bindings']
    delivery.credentials(run,[device])
    for binding in bindings:
        delivery.manage(run,data,'target',binding['id'],'--app-id',device['app_id'],'--chat-id',device['chat'])
        delivery.manage(run,data,'resume',binding['id'])
    for path in device['sources'].values():
        unsupported=source.inject(Path(path),'[图片：本地待支持，不计作云端接收]')
        unsupported.update(local_type=3,kind_name='image')
        with source.connect(path) as db:
            db.execute('UPDATE source SET payload=? WHERE local_id=?',(json.dumps(unsupported,ensure_ascii=False),unsupported['local_id']))
        source.inject(Path(path),'W2F-FANIN 两个群的相同正文 😀')
    first_collection=e2e.client(run,data,device['state'],'collect','--defer-unsupported')
    assert first_collection['deferred_count']==2
    events=e2e.client(run,data,device['state'],'pending')['events']
    assert len(events)==2 and {e['message']['local_id'] for e in events}=={3}
    assert len({e['event_id'] for e in events})==len({e['stream_id'] for e in events})==2
    assert {e['message']['talker'] for e in events}==set(device['sources'])
    assert e2e.client(run,data,device['state'],'upload')['errors']==[]
    delivery.once(run,data)
    receipts=delivery.sink(run)['receipts']
    assert len(receipts)==2 and len({r['request_id'] for r in receipts})==2
    assert {r['chat'] for r in receipts}=={device['chat']}
    assert len({json.loads(r['request'])['content'] for r in receipts})==1
    assert all(j['state']=='sent' for j in e2e.snapshot(run,data)['jobs'])
    # Pausing one binding must retain only its backlog, without blocking the other.
    delivery.manage(run,data,'pause',bindings[0]['id'])
    for index,path in enumerate(device['sources'].values()):
        source.inject(Path(path),'W2F-FANIN-'+str(index)+' 独立积压与投递')
    e2e.client(run,data,device['state'],'collect')
    assert e2e.client(run,data,device['state'],'upload')['errors']==[]
    delivery.once(run,data)
    first=delivery.manage(run,data,'status',bindings[0]['id'])
    second=delivery.manage(run,data,'status',bindings[1]['id'])
    assert [j['state'] for j in first['jobs']]==['sent','pending']
    assert [j['state'] for j in second['jobs']]==['sent','sent']
    assert len(delivery.sink(run)['receipts'])==3
    delivery.manage(run,data,'resume',bindings[0]['id'])
    delivery.once(run,data)
    for binding in bindings:
        delivery.manage(run,data,'pause',binding['id'])
    before=e2e.snapshot(run,data)
    statuses=[delivery.manage(run,data,'status',b['id']) for b in bindings]
    assert len(before['messages'])==len(before['jobs'])==4
    assert all(j['state']=='sent' for j in before['jobs'])
    for event in events:
        status,_=e2e.http(run,data,'/api/v1/events',device['credentials'],e2e.batch(device,[event]))
        assert status==200
    assert before==e2e.snapshot(run,data)
    assert statuses==[delivery.manage(run,data,'status',b['id']) for b in bindings]
    sink=delivery.sink(run)
    assert len(sink['attempts'])==len(sink['receipts'])==4
    assert {r['chat'] for r in sink['receipts']}=={device['chat']}
    assert e2e.client(run,data,device['state'],'status')['pending_count']==0
    assert len(e2e.client(run,data,device['state'],'deferred')['messages'])==2
    control.save(run/'evidence/fan-in-state.json',dict(cloud=before,bindings=statuses,feishu=sink))
    control.compose(run,data,'up','-d','--wait','sender')
    control.doctor(run)
    return dict(result='passed',devices=1,source_groups=2,feishu_targets=1,messages=4,
        same_local_id_and_text_preserved=True,independent_pause_and_backfill=True,
        replay_new_requests=0,historical_messages_uploaded=0,deferred_source_records=2)


def main():
    run=Path(control.launch(delivery=True))
    data=control.owned(run)[1]
    try:
        control.doctor(run)
        result=drive(run,data)
        control.save(run/'evidence/fan-in.json',result)
        print(json.dumps(dict(**result,evidence=str(run/'evidence'))))
    except BaseException as error:
        control.save(run/'evidence/fan-in.json',dict(result='failed',error_type=type(error).__name__))
        try:
            control.doctor(run)
        except BaseException:
            pass
        raise
    finally:
        control.cleanup(run)


if __name__=='__main__':
    main()
