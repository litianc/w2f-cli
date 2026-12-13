"""Server-rendered enrollment pages; business transitions use the API's service."""
import hashlib
import hmac
import html
import secrets
import urllib.parse
import uuid

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cloud.admin import check_origin, read_body
from cloud.enrollment import Enrollment
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError


def esc(value):
    return html.escape(str(value),quote=True)


def shell(content, title='试用者与设备'):
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>W2F 云端管理</title>
<style>body{{font:15px/1.6 system-ui;color:#17252e;background:#f4f6f8;margin:0}}
main{{max-width:1100px;margin:40px auto;padding:24px}}nav{{display:flex;flex-wrap:wrap;gap:24px}}
a{{color:#2359a3}}section{{background:white;border-radius:12px;padding:24px;margin:20px 0}}
label{{display:block;margin:12px 0}}input,select,textarea{{padding:8px;max-width:100%;box-sizing:border-box}}
button{{padding:8px 16px;cursor:pointer}}table{{border-collapse:collapse;width:100%}}
th,td{{padding:10px;text-align:left;border-bottom:1px solid #e5eaf0;vertical-align:top;overflow-wrap:anywhere}}
small{{color:#536571}}.mono{{font-family:monospace;overflow-wrap:anywhere}}.danger{{color:#a52a2a}}
.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;background:#eaf1fb;color:#1f4e8c}}
.badge-ext{{background:#fff2e5;color:#9a4d00}}.badge-ok{{background:#e6f4ea;color:#1e6a34}}.badge-warn{{background:#fce8e6;color:#a52a2a}}
.inline-form{{display:inline-block;margin:4px 8px 4px 0}}.grid{{display:flex;flex-wrap:wrap;gap:12px;align-items:end}}
</style><main><small>W2F · v0.4.0 云端原型</small><nav aria-label="管理导航">
<a href="/">运行概览</a><a href="/admin/overview">运行总览与诊断</a><a href="/admin/users">试用者与设备</a><a href="/admin/apps">飞书应用</a><a href="/admin/contacts">人员与联系人</a><a href="/admin/chats">建群与绑定</a></nav>
<h1>{esc(title)}</h1>{content}</main></html>'''


def hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def form(csrf, action, fields, content, target='/admin/action'):
    return f'<form method="post" action="{esc(target)}">'+hidden('csrf',csrf)+hidden('action',action)+\
        ''.join(hidden(k,v) for k,v in fields.items())+content+'</form>'


def reason(label):
    return f'<label>{esc(label)}<input name="reason" required maxlength="256"></label>'


def next_link(path, cursor):
    return f'<p><a href="{esc(path)}?after={esc(cursor)}">下一页</a></p>' if cursor is not None else ''


def csrf_token(settings):
    return hmac.new(settings.admin_password.encode(),b'w2f-v040-admin-forms',hashlib.sha256).hexdigest()


async def read_form(request, csrf):
    check_origin(request)
    if request.headers.get('content-type','').split(';')[0]!='application/x-www-form-urlencoded':
        raise ProtocolError('Form required')
    raw=await read_body(request)
    values=urllib.parse.parse_qs(raw.decode('utf-8'),keep_blank_values=True,max_num_fields=12)
    if any(len(v)!=1 for v in values.values()):
        raise ProtocolError('Duplicate fields')
    value={k:v[0] for k,v in values.items()}
    if not secrets.compare_digest(value.pop('csrf','').encode(),csrf.encode()):
        raise StoreError('form_expired')
    return value


async def read_multi_form(request, csrf, multi_keys=frozenset(), max_fields=128):
    check_origin(request)
    if request.headers.get('content-type','').split(';')[0]!='application/x-www-form-urlencoded':
        raise ProtocolError('Form required')
    raw=await read_body(request)
    values=urllib.parse.parse_qs(raw.decode('utf-8'),keep_blank_values=True,max_num_fields=max_fields)
    if any(len(v)!=1 for k,v in values.items() if k not in multi_keys):
        raise ProtocolError('Duplicate fields')
    value={k:(v if k in multi_keys else v[0]) for k,v in values.items()}
    if not secrets.compare_digest(value.pop('csrf','').encode(),csrf.encode()):
        raise StoreError('form_expired')
    return value


def install(app, store, authenticate):
    service = Enrollment(store)
    actor = store.settings.admin_user
    csrf = csrf_token(store.settings)

    @app.get('/admin/users',response_class=HTMLResponse,dependencies=[Depends(authenticate)])
    def users(after: str | None = None):
        page = service.users(after)
        rows = ''.join(f'<tr><td><a href="/admin/users/{esc(u["id"])}">{esc(u["display_name"] or u["id"])}</a></td>'
            f'<td class="mono">{esc(u["id"])}</td><td>{"可接入" if u["enabled"] else "已停用"}</td></tr>' for u in page['users'])
        create = form(csrf,'create_user',dict(request_id=uuid.uuid4()),
            '<label>试用者名称<input name="display_name" required maxlength="128"></label><button>创建试用者</button>')
        return HTMLResponse(shell(f'<section><h2>建立试用者</h2>{create}</section><section><h2>试用者列表</h2>'
            f'<table><thead><tr><th>名称</th><th>用户标识</th><th>接入授权</th></tr></thead><tbody>{rows}</tbody></table>'
            +next_link('/admin/users',page['next_after'])+'</section>'))

    @app.get('/admin/users/{user_id}',response_class=HTMLResponse,dependencies=[Depends(authenticate)])
    def user(user_id: str, devices_after: str | None = None, codes_after: str | None = None, audit_after: int = 0):
        u = service.user(user_id)
        devices = service.devices(user_id,devices_after)
        codes = service.codes(user_id,codes_after)
        history = service.history(user_id,audit_after)
        content = f'<section><h2>{esc(u["display_name"] or u["id"])}</h2><p class="mono">用户标识：{esc(user_id)}</p>'
        content += f'<p>接入授权：{"可接入" if u["enabled"] else "已停用"}</p>'
        content += (
            f'<p><a href="/admin/users/{esc(user_id)}/apps">管理飞书应用</a>'
            f' · <a href="/admin/users/{esc(user_id)}/contacts">管理联系人与实名</a>'
            f' · <a href="/admin/users/{esc(user_id)}/chats">建群与群绑定</a>'
            f' · <a href="/admin/overview?user_id={esc(user_id)}">运行总览与诊断</a></p>'
        )
        if u['enabled']:
            content += form(csrf,'disable_user',dict(user_id=user_id),reason('停用试用者原因')+
                            '<button class="danger">停用试用者</button>')
        content += '</section><section><h2>一次性接入码</h2><p>接入码有效期为 24 小时，仅显示一次。它只登记设备，登记后等待群配置。</p>'
        if u['enabled']:
            content += form(csrf,'create_code',dict(user_id=user_id,request_id=uuid.uuid4()),'<button>生成接入码</button>')
        states = dict(available='可使用',consumed='已使用',revoked='已撤销',expired='已过期')
        content += '<table><thead><tr><th>记录标识</th><th>状态</th><th>到期时间</th><th>操作</th></tr></thead><tbody>'
        for c in codes['codes']:
            action = (form(csrf,'revoke_code',dict(user_id=user_id,code_id=c['id']),reason('撤销原因')+'<button>撤销接入码</button>')
                      if c['state']=='available' else '')
            content += f'<tr id="code-{esc(c["id"])}"><td class="mono">{esc(c["id"])}</td><td>{states[c["state"]]}</td><td>{esc(c["expires_at"])}</td><td>{action}</td></tr>'
        content += '</tbody></table>'
        if codes['next_after']:
            content += f'<p><a href="?codes_after={esc(codes["next_after"])}">更多接入码</a></p>'
        content += '</section><section><h2>已登记设备</h2><p>这里显示登记和授权状态。登记完成后，等待管理员配置采集群。</p>'
        content += '<table><thead><tr><th>设备与源账号</th><th>平台与版本</th><th>登记时间</th><th>授权及操作</th></tr></thead><tbody>'
        for d in devices['devices']:
            active = d['enabled'] and u['enabled']
            action = (form(csrf,'disable_device',dict(user_id=user_id,device_id=d['id']),reason('停用设备原因')+'<button class="danger">停用设备</button>')
                      if active else '')
            content += f'<tr id="device-{esc(d["id"])}"><td class="mono">{esc(d["id"])}<br>{esc(d["source_account"])}</td>'
            content += f'<td>{esc(d["platform"])}<br>{esc(d["client_version"])}</td><td>{esc(d["registered_at"])}</td>'
            content += f'<td>{"授权有效" if active else "已停用"}{action}</td></tr>'
        content += '</tbody></table>'
        if devices['next_after']:
            content += f'<p><a href="?devices_after={esc(devices["next_after"])}">更多设备</a></p>'
        content += '</section><section><h2>接入引导</h2><p>将接入码通过私有渠道交给试用者，使用本版客户端的 enroll 命令。'
        content += '预检群仅用于读取器检查，不会启用采集或导入历史。源账号标识须由管理员和试用者核对；当前读取器未提供自动账户证明。</p>'
        content += '<p>登记使用设备自己的凭据。飞书应用 Secret 由管理员在云端另行配置。</p>'
        content += '<p>已有账号的再次登记须通过换机核对；停用设备保留原记录与本地数据。</p></section>'
        content += '<section><h2>操作记录</h2><table><thead><tr><th>操作</th><th>操作者</th><th>原因</th><th>时间</th></tr></thead><tbody>'
        names = dict(
            user_created='建立试用者',code_created='签发接入码',code_revoked='撤销接入码',
            device_enrolled='设备登记',device_disabled='停用设备',user_disabled='停用试用者',
            application_created='登记飞书应用',application_credentials_updated='更新应用凭据',
            application_enabled='启用飞书应用',application_disabled='停用飞书应用',
            application_removed='移除飞书应用',application_checked='检查应用权限',
            contact_created='新建联系人',contact_updated='更新联系人',
            contact_archived='归档联系人',contact_restored='恢复联系人',
            contact_wechat_linked='关联微信身份',contact_wechat_unlinked='解绑微信身份',
            contact_feishu_linked='关联飞书身份',contact_feishu_unlinked='解绑飞书身份',
            pending_sender_confirmed='确认待处理发言人',pending_sender_ignored='忽略待处理发言人',
            chat_created='创建飞书群',chat_creation_failed='建群被拒绝',
            chat_creation_needs_reconcile='建群结果待核对',chat_creation_reconciled='核对确认建群结果',
            chat_members_added='批量拉入群成员',binding_configured='配置群绑定',
            binding_delivery_enabled='启用飞书投递',binding_delivery_paused='暂停飞书投递',
        )
        content += ''.join(f'<tr><td>{esc(names.get(a["action"],a["action"]))}</td><td>{esc(a["actor"])}</td>'
            f'<td>{esc(a["reason"])}</td><td>{esc(a["created_at"])}</td></tr>' for a in history['audit'])
        content += '</tbody></table>'
        if history['next_after']:
            content += f'<p><a href="?audit_after={history["next_after"]}">更多操作记录</a></p>'
        return HTMLResponse(shell(content+'</section>'))

    @app.post('/admin/action',dependencies=[Depends(authenticate)])
    async def action(request: Request):
        try:
            value = await read_form(request,csrf)
            operation = value.pop('action','')
            if operation == 'create_user' and set(value)=={'request_id','display_name'}:
                result = await run_in_threadpool(service.create_user,**value,actor=actor)
                user_id = str(result['id'])
            else:
                user_id = value.pop('user_id','')
                if operation == 'create_code' and set(value)=={'request_id'}:
                    result = await run_in_threadpool(service.create_code,user_id,**value,actor=actor)
                    if result['code']:
                        display = '<p>请现在复制并私下交付，返回列表后不会再次显示。</p>'
                        display += f'<label>一次性接入码<input readonly size="48" value="{esc(result["code"])}"></label>'
                    else:
                        display = '<p>此请求已签发接入码，原码不能再次显示。若未取得原码，请撤销该记录后重新生成。</p>'
                    return HTMLResponse(shell(f'<section><h2>接入码签发结果</h2>{display}'
                        f'<p>记录标识：{esc(result["id"])}</p><a href="/admin/users/{esc(user_id)}">返回试用者与设备</a></section>'))
                elif operation == 'revoke_code' and set(value)=={'code_id','reason'}:
                    await run_in_threadpool(service.revoke_code,user_id,**value,actor=actor)
                elif operation == 'disable_user' and set(value)=={'reason'}:
                    await run_in_threadpool(service.disable,'user',user_id,user_id,**value,actor=actor)
                elif operation == 'disable_device' and set(value)=={'device_id','reason'}:
                    device_id = value.pop('device_id')
                    await run_in_threadpool(service.disable,'device',user_id,device_id,**value,actor=actor)
                else:
                    raise ProtocolError('Unknown action')
            return RedirectResponse('/admin/users/'+user_id,status_code=303)
        except (ProtocolError,ValueError,UnicodeError):
            return HTMLResponse(shell('<section><h2>操作未完成</h2><p>请检查输入，重新打开页面后再操作。</p></section>'),status_code=422)
        except StoreError as error:
            message = dict(not_found='该试用者或设备不存在。',user_disabled='试用者已停用，无法继续签发接入码。',
                code_already_consumed='接入码已使用。如需撤销设备授权，请停用对应设备。',
                origin_forbidden='请求来源不匹配，请返回后台再操作。',form_expired='表单已失效，请重新打开页面。',
                request_conflict='本次请求已有不同记录，请重新打开页面。').get(error.code,'请核对授权和记录后再操作。')
            return HTMLResponse(shell(f'<section><h2>操作未完成</h2><p>{esc(message)}</p></section>'),status_code=error.status)
