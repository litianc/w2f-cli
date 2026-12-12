"""Server-rendered Cloud Admin UI for owned-app group listing, idempotent creation, member pull, and bindings."""
from __future__ import annotations

import re
import urllib.parse
import uuid

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cloud.admin_ui import csrf_token, esc, form, next_link, read_multi_form, reason, shell
from cloud.applications import Applications
from cloud.chats import Chats
from cloud.contacts import Contacts
from cloud.enrollment import Enrollment
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError

_NOTICES = {
    'chat_created': '已创建飞书群并完成成员与状态检查，可在下方直接绑定微信源群。',
    'chat_needs_reconcile': '建群请求结果待核对（已保留请求记录，请勿自动重提交；请刷新可见群后核对登记）。',
    'chat_reconciled': '已核对并确认飞书群结果。',
    'members_pulled': '已完成内部同事批量拉群操作。',
    'binding_configured': '已保存微信源群到飞书群的绑定配置。',
    'delivery_updated': '已更新该绑定的飞书投递开关。',
}

_CREATION_STATES = {
    'creating': '创建中',
    'created': '已创建',
    'failed': '被拒绝（未创建）',
    'needs_reconcile': '结果待核对',
    'reconciled': '已核对确认',
}


def install(app, store, authenticate):
    enrollment = Enrollment(store)
    applications = Applications(store)
    contacts_svc = Contacts(store)
    chats_svc = Chats(store)
    actor = store.settings.admin_user
    csrf = csrf_token(store.settings)

    def g_form(action_name, fields, content):
        return form(csrf, action_name, fields, content, target='/admin/chats/action')

    @app.get('/admin/chats', response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def chats_index(after: str | None = None):
        page = enrollment.users(after)
        rows = ''.join(
            f'<tr><td><a href="/admin/users/{esc(u["id"])}/chats">{esc(u["display_name"] or u["id"])}</a></td>'
            f'<td class="mono">{esc(u["id"])}</td>'
            f'<td>{"可配置" if u["enabled"] else "已停用，保留记录"}</td></tr>'
            for u in page['users']
        )
        body = (
            '<section><h2>选择试用者配置飞书建群与微信群绑定</h2>'
            '<p>按试用者隔离其名下托管飞书应用、可见群列表、一键建群拉内部同事及微信源群绑定。</p>'
            '<table><thead><tr><th>试用者</th><th>用户标识</th><th>状态</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>'
            + next_link('/admin/chats', page['next_after'])
            + '</section>'
        )
        return HTMLResponse(shell(body, '建群与绑定'))

    @app.get('/admin/users/{user_id}/chats', response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def user_chats(
        user_id: str,
        app_id: str = '',
        chat_q: str = '',
        selected_chat_id: str = '',
        creation_id: str = '',
        notice: str = '',
    ):
        user = enrollment.user(user_id)
        apps_page = applications.list(user_id, limit=100)
        active_apps = [a for a in apps_page['apps'] if a['enabled'] and not a['removed']]
        selected_app = next((a for a in active_apps if str(a['id']) == app_id), active_apps[0] if active_apps else None)
        selected_app_id = str(selected_app['id']) if selected_app else ''

        devices = [d for d in enrollment.devices(user_id, limit=100)['devices'] if d['enabled']]
        all_internal = contacts_svc.list(user_id, member_type='internal', include_archived=False, limit=100)['contacts']
        app_code = selected_app['app_id'] if selected_app else ''
        linked_internal = []
        unlinked_internal = []
        for c in all_internal:
            fs = next((f for f in c['feishu_identities'] if f['feishu_app_id'] == app_code), None)
            if fs:
                linked_internal.append((c, fs))
            else:
                unlinked_internal.append(c)

        creations = chats_svc.list_creations(user_id, limit=50)['creations']
        bindings = chats_svc.list_bindings(user_id, limit=100)['bindings']

        content = (
            f'<p>所属试用者：<a href="/admin/users/{esc(user_id)}">{esc(user["display_name"] or user_id)}</a>'
            f' · <a href="/admin/users/{esc(user_id)}/apps">飞书应用</a>'
            f' · <a href="/admin/users/{esc(user_id)}/contacts">人员与联系人</a></p>'
        )
        if notice in _NOTICES:
            badge_cls = 'badge-warn' if notice == 'chat_needs_reconcile' else 'badge-ok'
            content += f'<section><p class="badge {badge_cls}">{esc(_NOTICES[notice])}</p>'
            if creation_id:
                try:
                    c_detail = chats_svc.get_creation(user_id, creation_id)
                    content += (
                        f'<p>建群请求 <span class="mono">{esc(c_detail["id"])}</span> · 状态：'
                        f'{esc(_CREATION_STATES.get(c_detail["status"], c_detail["status"]))}'
                        + (f' · 群 ID：<span class="mono">{esc(c_detail["chat_id"])}</span>' if c_detail.get('chat_id') else '')
                        + '</p>'
                    )
                except StoreError:
                    pass
            content += '</section>'

        # Section 1: Select owned app & inspect visible chats
        content += '<section><h2>选择托管飞书应用与已有群列表</h2>'
        if not active_apps:
            content += '<p>当前试用者暂无可用的托管飞书应用，请先到 <a href="/admin/users/' + esc(user_id) + '/apps">飞书应用</a> 登记并启用。</p>'
        else:
            app_options = ''.join(
                f'<option value="{esc(a["id"])}"{" selected" if str(a["id"]) == selected_app_id else ""}>'
                f'{esc(a["display_name"])} ({esc(a["app_id"])})</option>'
                for a in active_apps
            )
            content += (
                f'<form method="get" action="/admin/users/{esc(user_id)}/chats"><div class="grid">'
                f'<label>托管飞书应用<select name="app_id">{app_options}</select></label>'
                f'<label>按群名/chat_id 检索<input name="chat_q" value="{esc(chat_q)}" maxlength="128"></label>'
                '<button>加载可见群</button></div></form>'
            )
            try:
                chats_res = chats_svc.list_chats(user_id, selected_app_id, query=chat_q, page_size=50)
                if chats_res.get('permission_denied'):
                    scopes = ', '.join(chats_res.get('missing_scopes') or [])
                    content += (
                        f'<p class="danger">缺少读取可见群权限：{esc(chats_res.get("actionable_message", ""))}'
                        + (f'（缺失权限：{esc(scopes)}）' if scopes else '')
                        + '</p>'
                    )
                elif not chats_res.get('items'):
                    content += '<p>该机器人当前暂无可见已有群，可直接在下方「一键建群」或手动填入已加入的 chat_id。</p>'
                else:
                    member_checks = ''.join(
                        f'<label class="inline-form"><input type="checkbox" name="contact_ids" value="{esc(c["id"])}"> '
                        f'{esc(c["confirmed_name"])}</label>'
                        for c, _ in linked_internal
                    )
                    content += '<table><thead><tr><th>群名称与 chat_id</th><th>状态</th><th>操作</th></tr></thead><tbody>'
                    for item in chats_res['items']:
                        cid = item['chat_id']
                        pick_url = (
                            f'/admin/users/{esc(user_id)}/chats?'
                            + esc(urllib.parse.urlencode({'app_id': selected_app_id, 'selected_chat_id': cid, 'chat_q': chat_q}))
                        )
                        pull_ui = ''
                        if linked_internal:
                            pull_ui = g_form(
                                'pull_members',
                                dict(user_id=user_id, application_id=selected_app_id, chat_id=cid),
                                member_checks + '<button>拉入所选内部同事</button>',
                            )
                        content += (
                            f'<tr><td><strong>{esc(item["name"] or "未命名群")}</strong><br><span class="mono">{esc(cid)}</span></td>'
                            f'<td>{esc(item["chat_status"])}{" · 外部群" if item.get("external") else ""}</td>'
                            f'<td><a href="{pick_url}">选用此群绑定</a>{pull_ui}</td></tr>'
                        )
                    content += '</tbody></table>'
            except StoreError as exc:
                content += f'<p class="danger">获取群列表失败（{esc(exc.code)}）。</p>'
        content += '</section>'

        # Section 2: One-click idempotent group creation + pull internal colleagues
        content += '<section><h2>一键建群并拉入内部同事</h2>'
        content += '<p>严格限制仅允许标记为「内部同事」且关联当前应用飞书 open_id 的人员入群；外部联系人禁止出现在拉群选项中且接口严格拦截。</p>'
        if not active_apps or not user['enabled']:
            content += '<p>需先有启用的试用者与托管飞书应用才能创建群。</p>'
        else:
            owner_opts = '<option value="">（不指定，默认机器人为群主）</option>' + ''.join(
                f'<option value="{esc(c["id"])}">{esc(c["confirmed_name"])} ({esc(fs["feishu_open_id"])})</option>'
                for c, fs in linked_internal
            )
            colleague_boxes = ''.join(
                f'<label><input type="checkbox" name="contact_ids" value="{esc(c["id"])}"> '
                f'{esc(c["confirmed_name"])} <span class="mono">({esc(fs["feishu_open_id"])})</span></label>'
                for c, fs in linked_internal
            ) or '<p><small>当前应用下暂无已关联 open_id 的内部同事，可仅由机器人建群或下方手工补充 open_id。</small></p>'
            unlinked_note = ''
            if unlinked_internal:
                names = '、'.join(esc(c['confirmed_name']) for c in unlinked_internal[:10])
                unlinked_note = (
                    f'<p><small>另有 {len(unlinked_internal)} 位内部同事（{names}）尚未关联应用 '
                    f'<span class="mono">{esc(app_code)}</span> 的飞书 open_id，'
                    f'请前往 <a href="/admin/users/{esc(user_id)}/contacts?app_id={esc(selected_app_id)}">人员与联系人</a> 匹配。</small></p>'
                )
            content += g_form(
                'create_chat',
                dict(user_id=user_id, application_id=selected_app_id, request_id=uuid.uuid4()),
                '<label>新建飞书群名称（1–60 字）<input name="chat_name" required maxlength="60"></label>'
                '<label>群描述（可选）<input name="description" maxlength="256"></label>'
                f'<label>指定内部同事为群主（可选）<select name="owner_contact_id">{owner_opts}</select></label>'
                f'<div><strong>勾选要批量拉入的内部同事：</strong>{colleague_boxes}{unlinked_note}</div>'
                '<label>手工补充内部同事 open_id（逗号分隔，无通讯录权限兜底，可选）'
                '<input name="manual_open_ids" maxlength="1024" placeholder="ou_xxx,ou_yyy"></label>'
                '<button>一键建群并拉入内部同事</button>',
            )
        content += '</section>'

        # Section 3: Bind WeChat group -> Feishu group
        content += '<section><h2>配置微信源群绑定</h2>'
        if not active_apps or not devices or not user['enabled']:
            content += '<p>需至少有一台已启用的采集设备与一个已启用的托管飞书应用才能创建/配置群绑定。</p>'
        else:
            dev_opts = ''.join(
                f'<option value="{esc(d["id"])}">{esc(d["source_account"])} ({esc(d["id"])})</option>'
                for d in devices
            )
            app_opts = ''.join(
                f'<option value="{esc(a["id"])}"{" selected" if str(a["id"]) == selected_app_id else ""}>'
                f'{esc(a["display_name"])} ({esc(a["app_id"])})</option>'
                for a in active_apps
            )
            content += g_form(
                'bind_group',
                dict(user_id=user_id, request_id=uuid.uuid4()),
                f'<label>采集设备与微信源账号<select name="device_id">{dev_opts}</select></label>'
                '<label>微信源群标识（talker）<input name="talker" required maxlength="256" placeholder="例如 room@chatroom"></label>'
                f'<label>发送飞书应用<select name="application_id">{app_opts}</select></label>'
                f'<label>目标飞书群 chat_id<input name="chat_id" required maxlength="132" value="{esc(selected_chat_id)}" placeholder="oc_..."></label>'
                '<label><input type="checkbox" name="verify_target" value="true" checked> 绑定前校验机器人已入群及群详情</label>'
                '<label><input type="checkbox" name="enable_delivery" value="true"> 绑定后立即开启飞书投递（默认暂停）</label>'
                '<button>确认群绑定</button>',
            )
        content += '</section>'

        # Section 4: Existing bindings
        content += '<section><h2>已有群绑定</h2>'
        if not bindings:
            content += '<p>当前暂无群绑定记录。</p>'
        else:
            content += '<table><thead><tr><th>微信源群</th><th>目标应用与飞书群</th><th>投递状态</th><th>积压 / 待核对</th><th>操作</th></tr></thead><tbody>'
            for b in bindings:
                bid = str(b['id'])
                target_enable = not b['delivery_enabled']
                toggle_ui = ''
                if b['target_app_id'] and b['target_chat_id']:
                    toggle_ui = g_form(
                        'toggle_delivery',
                        dict(user_id=user_id, binding_id=bid, enabled='true' if target_enable else 'false'),
                        '<input name="reason" required maxlength="256" placeholder="操作原因"> '
                        + (f'<button>{"开启投递" if target_enable else "暂停投递"}</button>'),
                    )
                content += (
                    f'<tr><td class="mono">{esc(b["talker"])}<br><small>{esc(b["source_account"])}</small></td>'
                    f'<td class="mono">{esc(b["target_app_id"] or "未配置")}<br>{esc(b["target_chat_id"] or "—")}</td>'
                    f'<td>{"开启" if b["delivery_enabled"] else "暂停"}<br><small>{esc(b["pause_reason"] or "—")}</small></td>'
                    f'<td>{esc(b["pending"])} / {esc(b["unknown"])}</td>'
                    f'<td>{toggle_ui}</td></tr>'
                )
            content += '</tbody></table>'
        content += '</section>'

        # Section 5: Durable chat creation records & reconciliation
        content += '<section><h2>建群记录与待核对处置</h2>'
        if not creations:
            content += '<p>暂无建群记录。</p>'
        else:
            content += '<table><thead><tr><th>群名与请求 ID</th><th>应用</th><th>状态与 chat_id</th><th>成员结果与核对</th></tr></thead><tbody>'
            for cr in creations:
                cr_id = str(cr['id'])
                st = cr['status']
                st_label = _CREATION_STATES.get(st, st)
                pick = ''
                if cr.get('chat_id') and st in {'created', 'reconciled'}:
                    pick_url = (
                        f'/admin/users/{esc(user_id)}/chats?'
                        + esc(urllib.parse.urlencode({'app_id': str(cr['application_id']), 'selected_chat_id': cr['chat_id']}))
                    )
                    pick = f'<br><a href="{pick_url}">选用此群绑定</a>'
                reconcile_ui = ''
                if st in {'needs_reconcile', 'creating'}:
                    reconcile_ui = g_form(
                        'reconcile_creation',
                        dict(user_id=user_id, creation_id=cr_id),
                        '<input name="chat_id" required maxlength="132" placeholder="已核对的 oc_... 群ID"> '
                        '<input name="reason" required maxlength="256" placeholder="核对说明"> '
                        '<button>核对登记</button>',
                    )
                members_info = cr.get('members_result') or {}
                m_status = members_info.get('status') or '—'
                scopes = ', '.join(cr.get('missing_scopes') or [])
                content += (
                    f'<tr><td><strong>{esc(cr["chat_name"])}</strong><br><small class="mono">{esc(cr_id)}</small></td>'
                    f'<td class="mono">{esc(cr["app_id"])}</td>'
                    f'<td>{esc(st_label)}<br><span class="mono">{esc(cr.get("chat_id") or "—")}</span>{pick}</td>'
                    f'<td><small>成员状态：{esc(m_status)}'
                    + (f' · 缺失权限：{esc(scopes)}' if scopes else '')
                    + (f' · 错误：{esc(cr["error_code"])}' if cr.get('error_code') else '')
                    + f'</small>{reconcile_ui}</td></tr>'
                )
            content += '</tbody></table>'
        content += '</section>'
        return HTMLResponse(shell(content, '建群与绑定'))

    @app.post('/admin/chats/action', dependencies=[Depends(authenticate)])
    async def chats_action(request: Request):
        try:
            value = await read_multi_form(request, csrf, multi_keys={'contact_ids'})
            operation = value.pop('action', '')
            user_id = value.pop('user_id', '')
            params = {}
            if operation == 'create_chat' and {
                'application_id', 'request_id', 'chat_name', 'description',
                'owner_contact_id', 'manual_open_ids',
            } <= set(value) and set(value) <= {
                'application_id', 'request_id', 'chat_name', 'description',
                'owner_contact_id', 'contact_ids', 'manual_open_ids',
            }:
                value.setdefault('contact_ids', [])
                app_id_val = value.pop('application_id')
                raw_manual = value.pop('manual_open_ids')
                manual_ids = [x.strip() for x in re.split(r'[,\s]+', raw_manual) if x.strip()]
                res = await run_in_threadpool(
                    chats_svc.create_chat,
                    user_id,
                    app_id_val,
                    member_open_ids=manual_ids,
                    actor=actor,
                    **value,
                )
                params['app_id'] = app_id_val
                params['creation_id'] = str(res['id'])
                if res.get('chat_id'):
                    params['selected_chat_id'] = res['chat_id']
                params['notice'] = 'chat_needs_reconcile' if res['status'] == 'needs_reconcile' else 'chat_created'
            elif operation == 'pull_members' and {
                'application_id', 'chat_id'
            } <= set(value) and set(value) <= {
                'application_id', 'chat_id', 'contact_ids'
            }:
                value.setdefault('contact_ids', [])
                app_id_val = value.pop('application_id')
                chat_id_val = value.pop('chat_id')
                await run_in_threadpool(chats_svc.pull_members, user_id, app_id_val, chat_id_val, **value, actor=actor)
                params['app_id'] = app_id_val
                params['selected_chat_id'] = chat_id_val
                params['notice'] = 'members_pulled'
            elif operation == 'reconcile_creation' and set(value) == {'creation_id', 'chat_id', 'reason'}:
                res = await run_in_threadpool(chats_svc.reconcile_creation, user_id, **value, actor=actor)
                params['app_id'] = str(res['application_id'])
                if res.get('chat_id'):
                    params['selected_chat_id'] = res['chat_id']
                params['notice'] = 'chat_reconciled'
            elif operation == 'bind_group' and {
                'request_id', 'device_id', 'talker', 'application_id', 'chat_id'
            } <= set(value) and set(value) <= {
                'request_id', 'device_id', 'talker', 'application_id', 'chat_id', 'verify_target', 'enable_delivery'
            }:
                verify_target = value.pop('verify_target', '') == 'true'
                enable_delivery = value.pop('enable_delivery', '') == 'true'
                app_id_val = value['application_id']
                await run_in_threadpool(
                    chats_svc.bind_group,
                    user_id,
                    verify_target=verify_target,
                    enable_delivery=enable_delivery,
                    actor=actor,
                    **value,
                )
                params['app_id'] = app_id_val
                params['notice'] = 'binding_configured'
            elif operation == 'toggle_delivery' and set(value) == {'binding_id', 'enabled', 'reason'}:
                enabled = value.pop('enabled') == 'true'
                await run_in_threadpool(chats_svc.set_binding_delivery, user_id, enabled=enabled, **value, actor=actor)
                params['notice'] = 'delivery_updated'
            else:
                raise ProtocolError('Unknown action')
            qs = urllib.parse.urlencode(params)
            return RedirectResponse(f'/admin/users/{user_id}/chats' + (f'?{qs}' if qs else ''), status_code=303)
        except (ProtocolError, ValueError, UnicodeError):
            return HTMLResponse(
                shell('<section><h2>操作未完成</h2><p>请检查输入格式后再试。</p></section>', '建群与绑定'),
                status_code=422,
            )
        except StoreError as error:
            details = error.details or {}
            scopes = ', '.join(details.get('missing_scopes') or [])
            extra = f'（缺失权限：{scopes}）' if scopes else ''
            messages = dict(
                not_found='记录不存在或不属于所选试用者。',
                user_disabled='试用者已停用。',
                application_unavailable='所选飞书应用未启用或已移除。',
                external_contact_not_allowed='仅内部同事可被拉入飞书群，外部联系人禁止入群。',
                contact_feishu_unlinked='所选内部同事尚未关联当前飞书应用的 open_id。',
                chat_creation_conflict='同一建群请求的输入已变化，请勿复用原请求。',
                chat_creation_not_reconcilable='该建群记录当前状态不可核对。',
                permission_denied=f'飞书应用权限不足{extra}，请检查开放平台权限配置。',
                bot_not_in_chat='机器人尚未加入该飞书群，无法绑定。',
                chat_not_found='目标飞书群不存在或机器人不可见。',
                target_immutable='已有绑定的目标应用或群不可直接修改。',
                reconciliation_required='该绑定存在未核对的超时回执，请先核对再开启投递。',
                origin_forbidden='请求来源不匹配。',
                form_expired='表单已失效，请刷新页面。',
            )
            msg = messages.get(error.code, details.get('actionable_message') or f'操作未完成（{error.code}）。')
            return HTMLResponse(
                shell(f'<section><h2>操作未完成</h2><p>{esc(msg)}</p></section>', '建群与绑定'),
                status_code=error.status,
            )
