#!/usr/bin/env python3
"""Real administrator API and client enrollment against disposable HTTPS/Postgres."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

import control
import e2e


def admin(run, data, route, body=None, method=None, authenticated=True, origin=None):
    state = run/'runtime/state'
    headers = {'Content-Type':'application/json'}
    if authenticated:
        password = (state/'secrets/admin_password').read_text().strip()
        headers['Authorization'] = 'Basic '+base64.b64encode(('admin:'+password).encode()).decode()
    if origin:
        headers['Origin'] = origin
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(state/'pki/ca.crt'))))
    request = urllib.request.Request(data['url']+route, data=json.dumps(body).encode() if body is not None else None,
                                    headers=headers, method=method)
    try:
        response = opener.open(request, timeout=15)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        raw = response.read()
        result = json.loads(raw)
        assert (state/'secrets/admin_password').read_text().strip().encode() not in raw
        assert (state/'secrets/database_password').read_text().strip().encode() not in raw
        return response.code, result


def drive(run, data):
    assert admin(run,data,'/api/admin/users',authenticated=False)[0] == 401
    status, user = admin(run,data,'/api/admin/users',dict(request_id=str(uuid.uuid4()),display_name='接入验证 😀'))
    assert status == 200 and user['display_name'] == '接入验证 😀' and user['enabled']
    assert any(u['id'] == user['id'] for u in admin(run,data,'/api/admin/users')[1]['users'])
    base = '/api/admin/users/'+user['id']
    status, code = admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())))
    assert status == 200 and code['state'] == 'available' and len(code['code']) >= 32
    payload = dict(code=code['code'],device_id=str(uuid.uuid4()),source_account='verify-enrollment',
                   token='verify-device-'+uuid.uuid4().hex,client_version='0.4.0-dev.1',platform='darwin')
    status, registered = admin(run,data,'/api/v1/enrollments',payload,authenticated=False)
    assert status == 200 and registered['user_id'] == user['id']
    assert registered['configuration_status'] == 'awaiting_configuration'
    assert admin(run,data,'/api/v1/enrollments',payload,authenticated=False)[1] == registered
    devices = admin(run,data,base+'/devices')[1]['devices']
    assert len(devices) == 1 and devices[0]['id'] == payload['device_id']
    assert payload['token'] not in json.dumps(devices)
    cases = fault_checks(run,data,user,code,payload)
    e2e.prepare_guard(run,data)
    runtime = run/'runtime'
    source = runtime/'enrollment-source.sqlite3'
    e2e.source.initialize(source)
    e2e.source.inject(source,'接入前的历史不能自动导入')
    reader = runtime/'enrollment-reader'
    reader.write_text(f'#!{sys.executable}\nimport sys,json\nsys.path.insert(0,{str(Path(__file__).parent)!r})\nimport message_fixture as f\nwith f.connect({str(source)!r}) as db: result=f.read_page(db,sys.argv[1:])\nprint(json.dumps(result))\n')
    reader.chmod(0o700)
    _, second_code = admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())))
    code_file = runtime/'enrollment-code.json'
    code_file.write_text(json.dumps(dict(code=second_code['code'])))
    code_file.chmod(0o600)
    client_state = runtime/'enrollment-client'
    args = ('enroll','--reader',str(reader),'--account','verify-client-enrollment',
            '--probe-talker',e2e.source.TALKER,'--url',data['url'],
            '--ca-file',str(runtime/'state/pki/ca.crt'),'--code-file',str(code_file))
    enrolled = e2e.client(run,data,client_state,*args)
    assert enrolled['enrolled'] and enrolled['configuration_status']=='awaiting_configuration'
    assert e2e.client(run,data,client_state,*args) == enrolled
    assert e2e.client(run,data,client_state,'status')['streams']==[]
    assert e2e.client(run,data,client_state,'pending')['events']==[]
    # A local filesystem interruption leaves a durable success and its proof.
    # The next actual CLI invocation must reconcile and erase both secrets.
    _, interrupted_code=admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())))
    interrupted_file=runtime/'interrupted-code.json'
    interrupted_file.write_text(json.dumps(dict(code=interrupted_code['code'])));interrupted_file.chmod(0o600)
    interrupted_state=runtime/'interrupted-client'
    interrupted_args=('enroll','--reader',str(reader),'--account','verify-interrupted-client',
        '--probe-talker',e2e.source.TALKER,'--url',data['url'],
        '--ca-file',str(runtime/'state/pki/ca.crt'),'--code-file',str(interrupted_file))
    e2e.client(run,data,interrupted_state,*interrupted_args,cleanup_failure=True,ok=False)
    saved=json.loads((interrupted_state/'enrollment-result.json').read_text())
    assert (interrupted_state/'enrollment-pending.json').exists()
    interrupted_file.unlink()
    assert e2e.client(run,data,interrupted_state,*interrupted_args)==saved
    assert not (interrupted_state/'enrollment-pending.json').exists()
    assert not (interrupted_state/'enrollment-credentials.json').exists()
    cases.append('local_success_interrupted_cleanup_recovered')
    migration_check(run,data,reader,source)
    cases.append('populated_m1_database_upgrade_and_old_reader_compatibility')
    assert len(admin(run,data,base+'/devices')[1]['devices']) == 3
    _, lost_code = admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())))
    lost_file = runtime/'lost-code.json'
    lost_file.write_text(json.dumps(dict(code=lost_code['code'])));lost_file.chmod(0o600)
    lost_state = runtime/'lost-client'
    with e2e.lost_ack_proxy(run,data) as (port, attempts):
        lost_args = ('enroll','--reader',str(reader),'--account','verify-lost-client',
            '--probe-talker',e2e.source.TALKER,'--url',f'https://127.0.0.1:{port}',
            '--ca-file',str(runtime/'state/pki/ca.crt'),'--code-file',str(lost_file))
        failed = e2e.client(run,data,lost_state,*lost_args,ok=False,extra_port=port)
        assert failed['error']['code']=='cloud_retryable'
        proof = json.loads((lost_state/'enrollment-pending.json').read_text())
        assert len(attempts)==1 and attempts[0]['status']==200
        recovered = e2e.client(run,data,lost_state,*lost_args,extra_port=port)
        assert recovered['device_id']==proof['request']['device_id'] and len(attempts)==1
        assert not (lost_state/'enrollment-pending.json').exists()
        assert not (lost_state/'enrollment-credentials.json').exists()
        assert e2e.client(run,data,lost_state,'pending')['events']==[]
    cases.append('lost_enrollment_response_recovered_without_second_post')
    assert len(admin(run,data,base+'/devices')[1]['devices'])==4
    before = admin(run,data,base+'/audit')[1]
    control.compose(run,data,'up','-d','--force-recreate','--wait','--wait-timeout','120','db','app')
    control.doctor(run)
    assert admin(run,data,base+'/audit')[1]==before
    assert e2e.http(run,data,'/api/v1/enrollment',dict(token=payload['token']))[1]==registered
    cases.append('database_and_service_recreation')
    ingest_revocation(run,data)
    cases.append('ingest_coordinated_with_admin_disable')
    with control.browser_context(run,data) as (context, unexpected):
        page = context.new_page()
        actions = []
        page.on('response',lambda r: actions.append(dict(url=r.url,status=r.status,origin=r.request.headers.get('origin'))))
        try:
            response = page.goto(data['url']+'/admin/users')
            assert response.status == 200
            page.get_by_role('heading',name='试用者与设备',exact=True).wait_for()
            page.locator('input[name=csrf]').evaluate("e => e.remove()")
            page.get_by_label('试用者名称',exact=True).fill('缺少保护的请求')
            page.get_by_role('button',name='创建试用者',exact=True).click()
            assert '表单已失效' in page.locator('main').inner_text()
            page.goto(data['url']+'/admin/users')
            page.get_by_label('试用者名称',exact=True).fill('界面接入验证')
            page.get_by_role('button',name='创建试用者',exact=True).click()
            page.get_by_role('heading',name='界面接入验证',exact=True).wait_for()
            page.get_by_role('button',name='生成接入码',exact=True).click()
            ui_user = page.get_by_role('link',name='返回试用者与设备',exact=True).get_attribute('href').rsplit('/',1)[1]
            ui_code = page.get_by_label('一次性接入码',exact=True).input_value()
            assert len(ui_code) >= 32
            ui_file = runtime/'ui-code.json'
            ui_file.write_text(json.dumps(dict(code=ui_code)));ui_file.chmod(0o600)
            ui_state = runtime/'ui-client'
            ui_enrolled = e2e.client(run,data,ui_state,'enroll','--reader',str(reader),'--account','verify-ui-client',
                '--probe-talker',e2e.source.TALKER,'--url',data['url'],'--ca-file',str(runtime/'state/pki/ca.crt'),
                '--code-file',str(ui_file))
            assert ui_enrolled['user_id']==ui_user
            page.get_by_role('link',name='返回试用者与设备',exact=True).click()
            page.get_by_role('cell',name=ui_enrolled['device_id']+' verify-ui-client',exact=True).wait_for()
            assert page.get_by_text('已使用',exact=True).count()==1
            assert '0.4.0-dev.1' in page.locator('main').inner_text()
            page.get_by_label('停用设备原因',exact=True).fill('验证停用')
            page.get_by_role('button',name='停用设备',exact=True).click()
            page.get_by_role('cell',name='已停用',exact=True).wait_for()
            assert e2e.client(run,data,ui_state,'upload',ok=False)['error']['code']=='authorization_revoked'
            page.get_by_label('停用试用者原因',exact=True).fill('验证开户结束')
            page.get_by_role('button',name='停用试用者',exact=True).click()
            assert page.get_by_role('button',name='生成接入码',exact=True).count()==0
            assert not admin(run,data,'/api/admin/users/'+ui_user)[1]['enabled']
        finally:
            page.locator('input').evaluate_all("els => els.forEach(e => {e.value='[redacted]';e.setAttribute('value','[redacted]')})")
            (run/'evidence/enrollment-ui.html').write_text(page.content())
            (run/'evidence/enrollment-ui.aria.txt').write_text(page.locator('main').aria_snapshot())
            page.screenshot(path=str(run/'evidence/enrollment-ui.png'),full_page=True)
            control.save(run/'evidence/enrollment-ui-actions.json',actions)
    cases.append('browser_create_enroll_disable_and_csrf')
    return dict(result='passed',user_id=user['id'],cases=cases)


def fault_checks(run,data,user,code,payload):
    base='/api/admin/users/'+user['id']
    cases=[]
    assert admin(run,data,'/api/admin/users',dict(request_id=user['id'],display_name=user['display_name']))[1]==user
    assert admin(run,data,'/api/admin/users',dict(request_id=user['id'],display_name='changed'))[0]==409
    assert admin(run,data,base+'/codes',dict(request_id=code['id']))[1]['code'] is None
    assert admin(run,data,base+'/codes/'+code['id']+'/revoke',dict(reason='too late'))[0]==409
    assert e2e.http(run,data,'/api/admin/users',dict(token=payload['token']))[0]==401
    assert admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())),origin='https://untrusted.invalid')[0]==403
    assert admin(run,data,'/api/v1/enrollments',{**payload,'platform':[]},authenticated=False)[0]==422
    listed=admin(run,data,base+'/codes')[1]['codes']
    assert not any('hash' in k or k=='code' for row in listed for k in row)
    span=(datetime.fromisoformat(listed[0]['expires_at'])-datetime.now(timezone.utc)).total_seconds()
    assert 86000<span<=86400
    cases.append('request_idempotence_secret_boundaries_and_origin')
    _, revoke=admin(run,data,base+'/codes',dict(request_id=str(uuid.uuid4())))
    _, other=admin(run,data,'/api/admin/users',dict(request_id=str(uuid.uuid4()),display_name='归属隔离'))
    assert admin(run,data,'/api/admin/users/'+other['id']+'/codes/'+revoke['id']+'/revoke',dict(reason='wrong owner'))[0]==404
    assert admin(run,data,base+'/codes/'+revoke['id']+'/revoke',dict(reason='撤销测试'))[0]==200
    assert admin(run,data,'/api/v1/enrollments',{**payload,'code':revoke['code'],'device_id':str(uuid.uuid4())},authenticated=False)[0]==403
    cases.append('revocation_and_cross_user_isolation')
    _, concurrent=admin(run,data,'/api/admin/users/'+other['id']+'/codes',dict(request_id=str(uuid.uuid4())))
    first={**payload,'code':concurrent['code'],'source_account':'verify-concurrent',
           'device_id':str(uuid.uuid4()),'token':uuid.uuid4().hex+uuid.uuid4().hex}
    second={**first,'device_id':str(uuid.uuid4()),'token':uuid.uuid4().hex+uuid.uuid4().hex}
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(lambda v:admin(run,data,'/api/v1/enrollments',v,authenticated=False),(first,second)))
    assert sorted(status for status,_ in outcomes)==[200,401], [status for status,_ in outcomes]
    winner=first if outcomes[0][0]==200 else second
    with ThreadPoolExecutor(max_workers=2) as pool:
        retries=list(pool.map(lambda _:admin(run,data,'/api/v1/enrollments',winner,authenticated=False),range(2)))
    assert retries[0]==retries[1] and retries[0][0]==200
    otherbase='/api/admin/users/'+other['id']
    assert len(admin(run,data,otherbase+'/devices')[1]['devices'])==1
    assert sum(row['action']=='device_enrolled' for row in admin(run,data,otherbase+'/audit')[1]['audit'])==1
    _, next_code=admin(run,data,otherbase+'/codes',dict(request_id=str(uuid.uuid4())))
    fresh={**winner,'code':next_code['code'],'device_id':str(uuid.uuid4()),'token':uuid.uuid4().hex+uuid.uuid4().hex}
    assert admin(run,data,'/api/v1/enrollments',fresh,authenticated=False)[1]['error']=='account_requires_handover'
    assert admin(run,data,otherbase+'/devices/'+winner['device_id']+'/disable',dict(reason='停用历史设备'))[0]==200
    assert admin(run,data,'/api/v1/enrollments',fresh,authenticated=False)[1]['error']=='account_requires_handover'
    assert len(admin(run,data,otherbase+'/devices')[1]['devices'])==1
    assert admin(run,data,otherbase+'/disable',dict(reason='停用测试账号'))[0]==200
    assert admin(run,data,'/api/v1/enrollments',{**fresh,'source_account':'another-account'},authenticated=False)[0]==403
    assert e2e.http(run,data,'/api/v1/enrollment',dict(token=winner['token']))[0]==403
    cases.append('single_consumer_stable_retries_and_no_implicit_handover')
    pages=[];route='/api/admin/users?limit=1'
    while route:
        _,page=admin(run,data,route);pages.extend(row['id'] for row in page['users'])
        route='/api/admin/users?limit=1&after='+page['next_after'] if page['next_after'] else None
    assert set(pages)=={user['id'],other['id']} and len(pages)==2
    cases.append('bounded_pagination')
    return cases


def ingest_revocation(run,data):
    device=e2e.provision(run,data,'admin-revoke')
    e2e.source.inject(device['source'],'管理员停用与消息提交并发')
    e2e.client(run,data,device['state'],'collect')
    pending=e2e.client(run,data,device['state'],'pending')['events']
    base='/api/admin/users/'+device['spec']['user_id']
    def request(operation):
        if operation=='ingest':
            return e2e.http(run,data,'/api/v1/events',device['credentials'],e2e.batch(device,pending))
        return admin(run,data,base+'/devices/'+device['spec']['device_id']+'/disable',dict(reason='停用并发验证'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        intake,disabled=list(pool.map(request,('ingest','disable')))
    assert intake[0] in (200,403) and disabled[0]==200
    committed=e2e.snapshot(run,data)
    assert e2e.http(run,data,'/api/v1/events',device['credentials'],e2e.batch(device,pending))[0]==403
    assert e2e.snapshot(run,data)==committed
    assert e2e.client(run,data,device['state'],'upload',ok=False)['error']['code']=='authorization_revoked'
    assert e2e.client(run,data,device['state'],'pending')['events']==pending


def migration_check(run,data,reader,source):
    """Execute the pinned old persistence API, then current migration on its data."""
    state=run/'runtime/migration-client'
    identity=e2e.client(run,data,state,'init','--reader',str(reader),'--account','verify-migration')
    stream=e2e.client(run,data,state,'enable','--talker',e2e.source.TALKER)
    e2e.source.inject(source,'旧数据库升级必须保留的消息 😀')
    e2e.client(run,data,state,'collect')
    events=e2e.client(run,data,state,'pending')['events']
    assert len(events)==1
    spec=dict(user_id=str(uuid.uuid4()),device_id=identity['device_id'],source_account='verify-migration',
              bindings=[dict(id=str(uuid.uuid4()),stream_id=stream['id'],talker=e2e.source.TALKER)])
    revision='61f3ad8cfec54a35508ff1830f937e9974a8e208'
    old_source=subprocess.check_output(['git','show',revision+':cloud/store.py'],cwd=control.ROOT,text=True)
    # A second database belongs to this fixture's private volume. Only the
    # connection destination is redirected; both versions execute real SQL.
    e2e.command(run,data,'exec','-T','db','createdb','-U','w2f','verify_enrollment_upgrade')
    script='''import json,sys,types,uuid
import psycopg
from psycopg import sql
from cloud.app import Settings
from cloud.store import Store
from cloud.enrollment import Enrollment
value=json.load(sys.stdin)
connect=psycopg.connect
def dedicated(*args,**kwargs):
    kwargs['dbname']='verify_enrollment_upgrade'
    return connect(*args,**kwargs)
psycopg.connect=dedicated
legacy=types.ModuleType('m1_store')
exec(compile(value['old_source'],'M1/cloud/store.py','exec'),legacy.__dict__)
settings=Settings.from_env()
old=legacy.Store(settings);old.migrate()
credentials=old.provision(value['spec'])
receipt=old.ingest(credentials['token'],dict(**{k:v for k,v in credentials.items() if k!='token'},events=value['events']))
snapshots={}
with old.connection() as db:
    assert db.execute("SELECT to_regclass('public.w2f_admin_schema') AS name").fetchone()['name'] is None
    for table in ('w2f_users','w2f_devices','w2f_bindings','w2f_messages','w2f_delivery_jobs','w2f_generation'):
        rows=db.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier(table))).fetchall()
        assert len(rows)==1
        snapshots[table]=rows
current=Store(settings);current.migrate();current.migrate()
with current.connection() as db:
    for table,rows in snapshots.items():
        columns=sql.SQL(',').join(sql.Identifier(k) for k in rows[0])
        assert db.execute(sql.SQL('SELECT {} FROM {}').format(columns,sql.Identifier(table))).fetchall()==rows
    for table,version in (('w2f_schema',1),('w2f_delivery_schema',2),('w2f_admin_schema',1)):
        assert db.execute(sql.SQL('SELECT version FROM {}').format(sql.Identifier(table))).fetchall()==[{'version':version}]
assert current.session(credentials['token'])['generation']==receipt['generation']
assert current.message(value['events'][0]['event_id'],credentials['token'])['message']==value['events'][0]['message']
enrollment=Enrollment(current)
device=enrollment.devices(value['spec']['user_id'])['devices'][0]
assert device['client_version']=='legacy' and device['platform']=='unknown' and device['enabled']
user_id=str(uuid.uuid4())
enrollment.create_user(user_id,'升级后的接入','admin')
code=enrollment.create_code(user_id,str(uuid.uuid4()),'admin')
registered=enrollment.enroll(code['code'],str(uuid.uuid4()),'verify-after-upgrade',uuid.uuid4().hex+uuid.uuid4().hex,'0.4.0-dev.1','darwin')
assert registered['configuration_status']=='awaiting_configuration'
old.migrate()
assert old.message(value['events'][0]['event_id'])['message']==value['events'][0]['message']
print(json.dumps(dict(result='passed',tables_preserved=len(snapshots),events_preserved=1,core_version=1,delivery_version=2,admin_version=1)))
'''
    result=json.loads(e2e.command(run,data,'exec','-T','app','python','-c',script,
        stdin=json.dumps(dict(old_source=old_source,spec=spec,events=events))))
    control.save(run/'evidence/enrollment-migration.json',dict(**result,source_revision=revision,
        source_sha256=control.hashlib.sha256(old_source.encode()).hexdigest(),
        seam='real pinned/current persistence APIs; dedicated fixture PostgreSQL database'))


def main():
    run = Path(control.launch())
    print(run,flush=True)
    _,data = control.owned(run)
    result = dict(result='failed',mode='administrator-enrollment',release=data['release'])
    try:
        observed=drive(run,data)
        control.drive(run,'dashboard')
        result.update(observed)
        result['cases'].append('dashboard_capabilities_and_navigation')
    finally:
        control.save(run/'evidence/enrollment.json',result)
        result['cleanup'] = control.cleanup(run)['result']
        control.save(run/'evidence/enrollment.json',result)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
