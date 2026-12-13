#!/usr/bin/env python3
"""Drive administrator app management over real HTTPS/Postgres and an HTTP Feishu fixture."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import time
import uuid

import control
import e2e
import delivery
from enrollment import admin as request_admin

SECRETS=set()


def admin(run,data,route,body=None,**kwargs):
    if body and isinstance(body.get('app_secret'),str):
        SECRETS.add(body['app_secret'])
    status,result=request_admin(run,data,route,body,**kwargs)
    raw=json.dumps(result)
    assert not any(secret in raw for secret in SECRETS)
    assert '"secret_cipher"' not in raw and '"app_secret"' not in raw and '"tenant_access_token"' not in raw
    e2e.trace(run,data,'administrator_api',route=route,method='POST' if body is not None else 'GET',status=status,result=result)
    return status,result


def drive(run, data):
    _, user = admin(run,data,'/api/admin/users',dict(request_id=str(uuid.uuid4()),display_name='应用管理验证'))
    base='/api/admin/users/'+user['id']+'/apps'
    app_id='cli_verify_'+uuid.uuid4().hex
    secret='synthetic-'+uuid.uuid4().hex
    payload=dict(request_id=str(uuid.uuid4()),app_id=app_id,app_secret=secret,display_name='测试机器人')
    assert admin(run,data,base,payload,authenticated=False)[0]==401
    status, saved=admin(run,data,base,payload)
    assert status==200, f'Create app HTTP {status}'
    assert saved['app_id']==app_id and saved['display_name']=='测试机器人' and saved['secret_configured']
    assert secret not in json.dumps(saved)
    assert admin(run,data,base,payload)[1]==saved
    assert admin(run,data,base)[1]['apps']==[saved]
    assert admin(run,data,base+'/'+saved['id'])[1]==saved
    control.compose(run,data,'up','-d','--force-recreate','--wait','--wait-timeout','120','db','app')
    control.doctor(run)
    assert admin(run,data,base+'/'+saved['id'])[1]==saved
    e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={}))
    status, checked=admin(run,data,base+'/'+saved['id']+'/check',{})
    assert status==200, f'Check app HTTP {status}'
    control.save(run/'evidence/app-preflight.json',dict(status=status,checks=checked['checks']))
    assert checked['checks']==dict(authentication='passed',bot='passed',application_status='passed',
        chat_list='passed',target_delivery='not_checked'), checked['checks']
    assert checked['checked_at'] and secret not in json.dumps(checked)
    assert admin(run,data,base+'/'+saved['id'])[1]==checked
    cases=['persist_mask_and_recreate','bounded_selected_bot_permission_preflight']
    for mode, expected in [('empty','empty'),('permission','permission_denied'),('no_bot','not_checked')]:
        e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={},app_modes={app_id:mode}))
        status, observed=admin(run,data,base+'/'+saved['id']+'/check',{})
        assert status==200 and observed['checks']['chat_list']==expected
        assert secret not in json.dumps(observed)
        if mode=='no_bot':
            assert observed['checks']['bot']=='not_enabled'
    cases.append('permission_empty_and_bot_capability_distinguished')
    for state,expected in [(0,'pending_install'),(1,'tenant_disabled'),(3,'pending_enable'),
                           (4,'pending_enable'),(5,'license_disabled'),(6,'license_disabled')]:
        e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={},app_modes={app_id:'activation_'+str(state)}))
        observed=admin(run,data,base+'/'+saved['id']+'/check',{})[1]['checks']
        assert observed['bot']=='passed' and observed['application_status']==expected and observed['chat_list']=='not_checked'
    for mode,key,expected in [('invalid_bot','bot','invalid_response'),('invalid_chats','chat_list','invalid_response'),
                             ('auth_unavailable','authentication','unavailable'),('auth_invalid','authentication','rejected')]:
        e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={},app_modes={app_id:mode}))
        assert admin(run,data,base+'/'+saved['id']+'/check',{})[1]['checks'][key]==expected
    cases.append('tenant_activation_missing_capability_unavailability_and_malformed_responses_distinguished')
    e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={}))
    new_secret='synthetic-'+uuid.uuid4().hex
    status, changed=admin(run,data,base+'/'+saved['id']+'/credentials',dict(expected_revision=saved['revision'],
                         app_secret=new_secret,display_name='更新机器人'))
    assert status==200 and changed['app_id']==app_id and changed['revision']==2
    assert changed['checks'] is None and new_secret not in json.dumps(changed)
    assert admin(run,data,base+'/'+saved['id']+'/credentials',dict(expected_revision=1,app_secret=secret,display_name='陈旧修改'))[0]==409
    assert admin(run,data,base+'/'+saved['id']+'/credentials',dict(expected_revision=2,app_secret=new_secret,display_name='更新机器人',app_id='cli_other'))[0]==422
    assert admin(run,data,base+'/'+saved['id']+'/check',{})[1]['checks']['authentication']=='rejected'
    e2e.configure_feishu(run,data,dict(apps={app_id:new_secret},modes={}))
    assert admin(run,data,base+'/'+saved['id']+'/check',{})[1]['checks']['authentication']=='passed'
    _, other=admin(run,data,'/api/admin/users',dict(request_id=str(uuid.uuid4()),display_name='其他试用者'))
    wrong='/api/admin/users/'+other['id']+'/apps/'+saved['id']
    assert admin(run,data,wrong)[0]==404
    assert admin(run,data,wrong+'/check',{})[0]==404
    assert admin(run,data,wrong+'/credentials',dict(expected_revision=2,app_secret=new_secret,display_name='越权'))[0]==404
    for operation, enabled in [('disable',False),('enable',True),('remove',False)]:
        current=admin(run,data,base+'/'+saved['id'])[1]
        status, changed=admin(run,data,base+'/'+saved['id']+'/state',dict(action=operation,expected_revision=current['revision'],reason='验证'+operation))
        assert status==200 and changed['enabled']==enabled
        assert admin(run,data,base+'/'+saved['id']+'/bindings')[1]['bindings']==[]
    assert changed['removed'] and not changed['secret_configured']
    assert admin(run,data,base+'/'+saved['id']+'/state',dict(action='enable',expected_revision=changed['revision'],reason='不能复活旧记录'))[0]==409
    actions=[r['action'] for r in admin(run,data,'/api/admin/users/'+user['id']+'/audit')[1]['audit']]
    for action in ('application_created','application_credentials_updated','application_disabled','application_enabled','application_removed'):
        assert action in actions
    cases.append('credential_rotation_immutable_identity_owner_and_lifecycle')
    impact=managed_delivery(run,data)
    cases.append('managed_sender_cache_rotation_inflight_disable_and_unknown_preserved')
    browser(run,data,impact)
    cases.append('browser_application_create_check_rotate_disable_remove_and_csrf')
    return dict(result='passed',cases=cases)


def managed_delivery(run,data):
    control.compose(run,data,'stop','sender')
    e2e.prepare_guard(run,data)
    device=e2e.provision(run,data,'apps-owned')
    device.update(app_id='cli_verify_managed',chat='oc_verify_managed')
    base='/api/admin/users/'+device['spec']['user_id']+'/apps'
    secret='synthetic-'+uuid.uuid4().hex
    _, application=admin(run,data,base,dict(request_id=str(uuid.uuid4()),app_id=device['app_id'],app_secret=secret,display_name='有绑定的机器人'))
    route=base+'/'+application['id']
    binding=device['spec']['bindings'][0]['id']
    delivery.manage(run,data,'target',binding,'--app-id',device['app_id'],'--chat-id',device['chat'])
    delivery.manage(run,data,'resume',binding)
    other=e2e.provision(run,data,'apps-foreign')
    try:
        delivery.manage(run,data,'target',other['spec']['bindings'][0]['id'],'--app-id',device['app_id'],'--chat-id',device['chat'])
        raise AssertionError('Cross-user active application selection succeeded')
    except RuntimeError:
        pass
    e2e.configure_feishu(run,data,dict(apps={device['app_id']:secret},modes={}))
    events=delivery.collect(run,data,device,['管理应用的第一条文本'])
    control.compose(run,data,'up','-d','--wait','sender')
    delivery.wait_for(lambda: len(delivery.requests(run,device,'receipts'))==1)
    sender=control.output('docker','ps','-q','--filter','label=com.docker.compose.project='+data['project'],
                          '--filter','label=com.docker.compose.service=sender')
    def state(operation):
        current=admin(run,data,route)[1]
        status,result=admin(run,data,route+'/state',dict(action=operation,expected_revision=current['revision'],reason='关联绑定验证'))
        assert status==200
        return result
    state('disable')
    delivery.collect(run,data,device,['停用期间继续存档'])
    assert not delivery.manage(run,data,'status',binding)['active']
    time.sleep(2.5)
    assert len(delivery.requests(run,device))==1
    assert admin(run,data,route+'/bindings')[1]['bindings'][0]['pending']==1
    updated='synthetic-'+uuid.uuid4().hex
    current=admin(run,data,route)[1]
    assert admin(run,data,route+'/credentials',dict(expected_revision=current['revision'],app_secret=updated,display_name='更新发送器凭据'))[0]==200
    e2e.configure_feishu(run,data,dict(apps={device['app_id']:updated},modes={}))
    state('enable')
    delivery.wait_for(lambda: len(delivery.requests(run,device,'receipts'))==2)
    assert sender==control.output('docker','ps','-q','--filter','label=com.docker.compose.project='+data['project'],
                                '--filter','label=com.docker.compose.service=sender')
    with sqlite3.connect(run/'runtime/feishu/sink.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM auth_attempts WHERE app=? AND accepted=1',(device['app_id'],)).fetchone()[0]==2
    dump=e2e.command(run,data,'exec','-T','db','pg_dump','-U','w2f','w2f')
    assert secret not in dump and updated not in dump
    e2e.configure_feishu(run,data,dict(apps={device['app_id']:updated},modes={device['chat']:'hold'}))
    delivery.collect(run,data,device,['等待回执时停用应用'])
    delivery.wait_for(lambda: len(delivery.requests(run,device))==3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopped=pool.submit(state,'disable')
        time.sleep(.3)
        assert not stopped.done(), 'Disable completed before the in-flight receipt'
        (run/'runtime/feishu/release-hold').touch()
        assert not stopped.result(timeout=15)['enabled']
    assert delivery.manage(run,data,'status',binding)['jobs'][-1]['state']=='sent'
    state('enable')
    e2e.configure_feishu(run,data,dict(apps={device['app_id']:updated},modes={device['chat']:'drop'}))
    delivery.collect(run,data,device,['未知回执必须保留'])
    delivery.wait_for(lambda: delivery.manage(run,data,'status',binding)['jobs'][-1]['state']=='unknown')
    control.compose(run,data,'stop','sender')
    current=delivery.manage(run,data,'status',binding)
    delivery.once(run,data,current['parts'][-1]['uncertain_since']+3600)
    before=delivery.manage(run,data,'status',binding)
    assert before['pause_reason']=='unknown_expired'
    state('disable');state('enable')
    assert delivery.once(run,data)['results']==[]
    state('remove')
    after=delivery.manage(run,data,'status',binding)
    assert after['jobs']==before['jobs'] and after['parts']==before['parts'] and after['pause_reason']=='unknown_expired'
    related=admin(run,data,route+'/bindings')[1]
    assert related['total']==1 and related['bindings'][0]['pending']==related['bindings'][0]['unknown']==1
    assert e2e.http(run,data,'/api/v1/messages/'+events[0]['event_id'],device['credentials'])[0]==200
    assert device['app_id'] not in json.dumps(e2e.http(run,data,'/api/v1/session',device['credentials'])[1])
    control.save(run/'evidence/apps-binding-impact.json',dict(result='passed',related=related,delivery=after,
        sender_process_retained=True,cached_credential_rotation=True,backup_contains_no_plaintext_secret=True))
    control.compose(run,data,'up','-d','--wait','sender')
    control.doctor(run)
    return dict(user_id=device['spec']['user_id'],application_id=application['id'])


def browser(run,data,impact):
    secret='synthetic-'+uuid.uuid4().hex
    app_id='cli_verify_ui_'+uuid.uuid4().hex
    with control.browser_context(run,data) as (context, unexpected):
        page=context.new_page()
        actions=[]
        page.on('response',lambda r: actions.append(dict(url=r.url,status=r.status)))
        try:
            page.goto(data['url']+'/admin/users')
            page.get_by_label('试用者名称',exact=True).fill('界面应用试用者')
            page.get_by_role('button',name='创建试用者',exact=True).click()
            user_id=page.url.rsplit('/',1)[1]
            assert page.get_by_role('link',name='管理飞书应用',exact=True).get_attribute('href')=='/admin/users/'+user_id+'/apps'
            page.goto(data['url']+'/admin/apps')
            page.get_by_role('link',name='界面应用试用者',exact=True).click()
            page.get_by_label('应用显示名',exact=True).fill('界面机器人')
            page.get_by_label('App ID',exact=True).fill(app_id)
            page.get_by_label('App Secret',exact=True).fill(secret)
            page.get_by_role('button',name='保存应用',exact=True).click()
            application_id=page.url.rsplit('/',1)[1]
            route='/api/admin/users/'+user_id+'/apps/'+application_id
            saved=admin(run,data,route)[1]
            assert saved['app_id']==app_id and saved['secret_configured']
            assert secret not in page.content()
            e2e.configure_feishu(run,data,dict(apps={app_id:secret},modes={}))
            page.get_by_role('button',name='检查认证与权限',exact=True).click()
            page.get_by_text('群检索：已通过',exact=True).wait_for()
            assert admin(run,data,route)[1]['checks']['authentication']=='passed'
            new_secret='synthetic-'+uuid.uuid4().hex
            page.get_by_label('应用显示名',exact=True).fill('界面更新机器人')
            page.get_by_label('新 App Secret',exact=True).fill(new_secret)
            page.get_by_role('button',name='更新凭据',exact=True).click()
            assert admin(run,data,route)[1]['revision']==2 and new_secret not in page.content()
            page.locator('form').filter(has=page.get_by_role('button',name='停用应用',exact=True)).locator('input[name=csrf]').evaluate('e=>e.remove()')
            page.get_by_label('停用原因',exact=True).fill('保护拒绝')
            page.get_by_role('button',name='停用应用',exact=True).click()
            assert '表单已失效' in page.locator('main').inner_text()
            assert admin(run,data,route)[1]['enabled']
            page.goto(data['url']+'/admin/users/'+user_id+'/apps/'+application_id)
            page.get_by_label('停用原因',exact=True).fill('界面停用')
            page.get_by_role('button',name='停用应用',exact=True).click()
            assert not admin(run,data,route)[1]['enabled']
            page.get_by_label('启用原因',exact=True).fill('界面启用')
            page.get_by_role('button',name='启用应用',exact=True).click()
            assert admin(run,data,route)[1]['enabled']
            page.get_by_label('移除原因',exact=True).fill('界面移除')
            page.get_by_role('button',name='移除应用',exact=True).click()
            assert admin(run,data,route)[1]['removed']
            page.get_by_text('已移除，历史保留',exact=True).wait_for()
            page.goto(data['url']+'/admin/users/'+impact['user_id']+'/apps/'+impact['application_id'])
            page.get_by_role('cell',name='oc_verify_managed',exact=True).wait_for()
            page.get_by_role('cell',name='关闭 unknown_expired',exact=True).wait_for()
            page.get_by_text('关联绑定总数：1，本页显示：1。',exact=True).wait_for()
        finally:
            page.locator('input').evaluate_all("els=>els.forEach(e=>{e.value='[redacted]';e.setAttribute('value','[redacted]')})")
            (run/'evidence/apps-ui.html').write_text(page.content())
            (run/'evidence/apps-ui.aria.txt').write_text(page.locator('main').aria_snapshot())
            page.screenshot(path=str(run/'evidence/apps-ui.png'),full_page=True)
            control.save(run/'evidence/apps-ui-actions.json',actions)


def main():
    run=Path(control.launch(delivery=True))
    data=control.owned(run)[1]
    try:
        control.doctor(run)
        result=drive(run,data)
        control.drive(run,'dashboard')
        control.save(run/'evidence/apps.json',result)
        print(json.dumps(dict(result='passed',evidence=str(run/'evidence'))))
    except BaseException:
        control.save(run/'evidence/apps.json',dict(result='failed'))
        try:
            logs=e2e.command(run,data,'logs','--tail','60','app','feishu-mock')
            sensitive=list(SECRETS)+[p.read_text().strip() for p in (run/'runtime/state/secrets').iterdir() if p.is_file()]
            sensitive+=list(json.loads((run/'runtime/feishu/control.json').read_text()).get('apps',{}).values())
            for value in sensitive:
                if value:
                    logs=logs.replace(value,'[redacted]')
            (run/'evidence/apps-service.log').write_text(logs)
        except BaseException as diagnostic:
            control.save(run/'evidence/apps-diagnostics.json',dict(error_type=type(diagnostic).__name__))
        print('App proof failed; evidence: '+str(run/'evidence'),file=sys.stderr)
        try:
            control.doctor(run)
        except BaseException:
            pass
        raise
    finally:
        control.cleanup(run)


if __name__=='__main__':
    main()
