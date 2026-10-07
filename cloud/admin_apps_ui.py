"""Administrator Feishu application pages using the same transitions as the JSON API."""
import uuid

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cloud.admin_ui import csrf_token, esc, form, next_link, read_form, reason, shell
from cloud.applications import Applications
from cloud.enrollment import Enrollment
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError

STATES=dict(passed='已通过',not_checked='未检查',empty='权限已通过，暂无可见群',
    permission_denied='缺少权限',not_enabled='未启用机器人能力',rejected='被拒绝，请检查配置',
    pending_install='等待租户安装应用',tenant_disabled='租户已停用应用',pending_enable='等待租户启用应用',
    license_disabled='应用授权或套餐已失效',
    unavailable='暂时不可用，请稍后检查',invalid_response='返回异常，请重新检查')


def status(application):
    return '已移除，历史保留' if application['removed'] else '已启用' if application['enabled'] else '已停用'


def install(app, store, authenticate):
    service=Applications(store)
    enrollment=Enrollment(store)
    actor=store.settings.admin_user
    csrf=csrf_token(store.settings)

    def app_form(action, fields, content):
        return form(csrf,action,fields,content,target='/admin/apps/action')

    @app.get('/admin/apps',response_class=HTMLResponse,dependencies=[Depends(authenticate)])
    def index(after: str | None = None):
        page=enrollment.users(after)
        rows=''.join(f'<tr><td><a href="/admin/users/{esc(u["id"])}/apps">{esc(u["display_name"] or u["id"])}</a></td>'
                     f'<td>{"可管理" if u["enabled"] else "已停用，保留记录"}</td></tr>' for u in page['users'])
        return HTMLResponse(shell('<section><h2>选择所属试用者</h2><p>管理员集中配置每位试用者提供的飞书应用。</p>'
            '<table><thead><tr><th>试用者</th><th>授权状态</th></tr></thead><tbody>'+rows+'</tbody></table>'
            +next_link('/admin/apps',page['next_after'])+'</section>','飞书应用'))

    @app.get('/admin/users/{user_id}/apps',response_class=HTMLResponse,dependencies=[Depends(authenticate)])
    def applications(user_id: str, after: str | None = None):
        user=enrollment.user(user_id)
        page=service.list(user_id,after)
        content=f'<p>所属试用者：<a href="/admin/users/{esc(user_id)}">{esc(user["display_name"] or user_id)}</a></p>'
        if user['enabled']:
            content+='<section><h2>登记飞书应用</h2>'+app_form('create',dict(user_id=user_id,request_id=uuid.uuid4()),
                '<label>应用显示名<input name="display_name" required maxlength="128"></label>'
                '<label>App ID<input name="app_id" required maxlength="132" autocomplete="off"></label>'
                '<label>App Secret<input name="app_secret" type="password" required maxlength="512" autocomplete="new-password"></label>'
                '<p>Secret 保存后仅显示掩码，由云端使用。</p><button>保存应用</button>')+'</section>'
        rows=''.join(f'<tr><td><a href="/admin/users/{esc(user_id)}/apps/{esc(a["id"])}">{esc(a["display_name"])}</a></td>'
                    f'<td class="mono">{esc(a["app_id"])}</td><td>{esc(status(a))}</td>'
                    f'<td>{"••••••••" if a["secret_configured"] else "未配置"}</td></tr>' for a in page['apps'])
        content+='<section><h2>应用列表</h2><table><thead><tr><th>显示名</th><th>App ID</th><th>状态</th><th>Secret</th></tr></thead><tbody>'+rows+'</tbody></table>'
        return HTMLResponse(shell(content+next_link('/admin/users/'+user_id+'/apps',page['next_after'])+'</section>','飞书应用'))

    @app.get('/admin/users/{user_id}/apps/{application_id}',response_class=HTMLResponse,dependencies=[Depends(authenticate)])
    def detail(user_id: str, application_id: str, after: str | None = None):
        user=enrollment.user(user_id)
        a=service.get(user_id,application_id)
        related=service.bindings(user_id,application_id,after)
        fields=dict(user_id=user_id,application_id=application_id)
        version=dict(**fields,expected_revision=a['revision'])
        content=f'<p>所属试用者：{esc(user["display_name"] or user_id)} · <a href="/admin/users/{esc(user_id)}/apps">返回应用列表</a></p>'
        content+=f'<section><h2>{esc(a["display_name"])}</h2><p class="mono">App ID：{esc(a["app_id"])}</p><p>{esc(status(a))}</p>'
        content+=f'<p>Secret：{"••••••••" if a["secret_configured"] else "未配置"}</p><p>配置版本：{a["revision"]}</p></section>'
        content+='<section><h2>认证与权限检查</h2><p>以所选应用身份检查；不会取得试用者的通讯录授权。</p>'
        checks=a['checks'] or {}
        for key,name in [('authentication','认证'),('bot','机器人'),('application_status','租户应用状态'),
                         ('chat_list','群检索'),('target_delivery','目标群发送与回查')]:
            content+=f'<p>{name}：{esc(STATES.get(checks.get(key,"not_checked"),"返回异常"))}</p>'
        if a['checked_at']:
            content+=f'<p>最近检查：{esc(a["checked_at"])}</p>'
        content+='<p>群检索仅覆盖机器人可见群；缺权限时检查开放平台群读取权限（如 im:chat:read）并发布应用。发送与回查需在目标群另行验证。</p>'
        if a['enabled'] and not a['removed'] and user['enabled']:
            content+=app_form('check',fields,'<button>检查认证与权限</button>')
        content+='</section><section><h2>关联绑定与操作影响</h2>'
        content+=f'<p>关联绑定总数：{related["total"]}，本页显示：{len(related["bindings"])}。</p>'
        content+='<p>停用应用阻止后续飞书投递，采集与存档继续。启用后，原投递开关开启的绑定继续工作；待核对状态仍须单独处理。移除清除凭据，保留绑定、历史和积压。</p>'
        content+='<table><thead><tr><th>源群与绑定</th><th>目标群</th><th>投递开关及暂停原因</th><th>积压 / 待核对</th></tr></thead><tbody>'
        for b in related['bindings']:
            content+=f'<tr><td>{esc(b["talker"])}<br><small class="mono">{esc(b["id"])}</small></td>'
            content+=f'<td class="mono">{esc(b["target_chat_id"])}</td><td>{"开启" if b["delivery_enabled"] else "关闭"}<br>{esc(b["pause_reason"] or "—")}</td>'
            content+=f'<td>{b["pending"]} / {b["unknown"]}</td></tr>'
        content+='</tbody></table>'+next_link('/admin/users/'+user_id+'/apps/'+application_id,related['next_after'])+'</section>'
        if not a['removed']:
            content+='<section><h2>更新凭据</h2><p>App ID 不可修改；更换发送应用须建立新绑定。更新同一应用保留原有记录。</p>'
            if user['enabled']:
                content+=app_form('update',version,f'<label>应用显示名<input name="display_name" required maxlength="128" value="{esc(a["display_name"])}"></label>'
                    '<label>新 App Secret<input name="app_secret" type="password" required maxlength="512" autocomplete="new-password"></label><button>更新凭据</button>')
            content+='</section><section><h2>启停与移除</h2>'
            if a['enabled']:
                content+=app_form('disable',version,reason('停用原因')+'<button class="danger">停用应用</button>')
            elif user['enabled']:
                content+=app_form('enable',version,reason('启用原因')+'<button>启用应用</button>')
            content+=app_form('remove',version,reason('移除原因')+'<button class="danger">移除应用</button>')+'</section>'
        content+=f'<section><h2>操作记录</h2><a href="/admin/users/{esc(user_id)}">查看试用者操作记录</a></section>'
        return HTMLResponse(shell(content,'飞书应用详情'))

    @app.post('/admin/apps/action',dependencies=[Depends(authenticate)])
    async def action(request: Request):
        try:
            value=await read_form(request,csrf)
            operation=value.pop('action','')
            user_id=value.pop('user_id','')
            if operation=='create' and set(value)=={'request_id','app_id','app_secret','display_name'}:
                result=await run_in_threadpool(service.create,user_id,**value,actor=actor)
                application_id=str(result['id'])
            else:
                application_id=value.pop('application_id','')
                if operation=='check' and not value:
                    await run_in_threadpool(service.check,user_id,application_id,actor=actor)
                elif operation=='update' and set(value)=={'expected_revision','app_secret','display_name'}:
                    value['expected_revision']=int(value['expected_revision'])
                    await run_in_threadpool(service.update,user_id,application_id,**value,actor=actor)
                elif operation in {'enable','disable','remove'} and set(value)=={'expected_revision','reason'}:
                    value['expected_revision']=int(value['expected_revision'])
                    await run_in_threadpool(service.state,user_id,application_id,operation,**value,actor=actor)
                else:
                    raise ProtocolError('Unknown action')
            return RedirectResponse('/admin/users/'+user_id+'/apps/'+application_id,status_code=303)
        except (ProtocolError,ValueError,UnicodeError):
            return HTMLResponse(shell('<section><h2>操作未完成</h2><p>请检查输入并重新打开页面。</p></section>','飞书应用'),status_code=422)
        except StoreError as error:
            message=dict(form_expired='表单已失效，请重新打开页面。',origin_forbidden='请求来源不匹配。',
                not_found='记录不存在或不属于所选试用者。',application_conflict='应用已登记或与原有归属冲突。',
                application_changed='配置已变化，请刷新后确认。',application_removed='应用已移除，历史保留。',
                application_unavailable='应用已停用，不能继续检查。',user_disabled='试用者已停用。').get(error.code,'请核对授权和配置后重试。')
            return HTMLResponse(shell('<section><h2>操作未完成</h2><p>'+esc(message)+'</p></section>','飞书应用'),status_code=error.status)
