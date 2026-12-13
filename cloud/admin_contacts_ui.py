"""Server-rendered Cloud Admin UI for contacts, internal/external tagging, and Feishu directory matching."""
from __future__ import annotations

import urllib.parse
import uuid

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cloud.admin_ui import csrf_token, esc, form, next_link, read_form, reason, shell
from cloud.applications import Applications
from cloud.chats import Chats
from cloud.contacts import Contacts
from cloud.enrollment import Enrollment
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError

_NOTICES = {
    'contact_created': '已创建联系人。',
    'contact_updated': '已更新联系人信息（仅对后续新消息生效）。',
    'contact_archived': '联系人已归档。',
    'contact_restored': '联系人已恢复。',
    'wechat_linked': '已关联微信发言人身份。',
    'wechat_unlinked': '已解绑微信发言人身份。',
    'feishu_linked': '已关联飞书同事身份。',
    'feishu_unlinked': '已解绑飞书同事身份。',
    'pending_confirmed': '已确认待处理微信发言人。',
    'pending_ignored': '已忽略该待处理微信发言人。',
}


def install(app, store, authenticate):
    enrollment = Enrollment(store)
    applications = Applications(store)
    contacts_svc = Contacts(store)
    chats_svc = Chats(store)
    actor = store.settings.admin_user
    csrf = csrf_token(store.settings)

    def c_form(action_name, fields, content):
        return form(csrf, action_name, fields, content, target='/admin/contacts/action')

    @app.get('/admin/contacts', response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def contacts_index(after: str | None = None):
        page = enrollment.users(after)
        rows = ''.join(
            f'<tr><td><a href="/admin/users/{esc(u["id"])}/contacts">{esc(u["display_name"] or u["id"])}</a></td>'
            f'<td class="mono">{esc(u["id"])}</td>'
            f'<td>{"可管理" if u["enabled"] else "已停用，保留记录"}</td></tr>'
            for u in page['users']
        )
        body = (
            '<section><h2>选择试用者管理联系人与实名</h2>'
            '<p>按试用者严格隔离联系人、内部/外部标签、待确认微信发言人及飞书同事身份。</p>'
            '<table><thead><tr><th>试用者</th><th>用户标识</th><th>状态</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>'
            + next_link('/admin/contacts', page['next_after'])
            + '</section>'
        )
        return HTMLResponse(shell(body, '人员与联系人'))

    @app.get('/admin/users/{user_id}/contacts', response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def user_contacts(
        user_id: str,
        app_id: str = '',
        q: str = '',
        dir_q: str = '',
        dir_dept: str = '0',
        dir_mobile: str = '',
        dir_email: str = '',
        search: str = '',
        include_archived: bool = False,
        notice: str = '',
    ):
        user = enrollment.user(user_id)
        apps_page = applications.list(user_id, limit=100)
        active_apps = [a for a in apps_page['apps'] if a['enabled'] and not a['removed']]
        selected_app = next((a for a in active_apps if str(a['id']) == app_id), active_apps[0] if active_apps else None)

        all_active = contacts_svc.list(user_id, include_archived=False, limit=100)['contacts']
        internal_contacts = [c for c in all_active if c['member_type'] == 'internal']
        listed_contacts = contacts_svc.list(
            user_id, include_archived=include_archived, query=q or None, limit=100,
        )['contacts']
        pending = contacts_svc.list_pending_senders(user_id, status='pending', limit=100)['pending_senders']

        content = (
            f'<p>所属试用者：<a href="/admin/users/{esc(user_id)}">{esc(user["display_name"] or user_id)}</a>'
            f' · <a href="/admin/users/{esc(user_id)}/apps">飞书应用</a>'
            f' · <a href="/admin/users/{esc(user_id)}/chats">建群与群绑定</a></p>'
        )
        if notice in _NOTICES:
            content += f'<section><p class="badge badge-ok">{esc(_NOTICES[notice])}</p></section>'

        # Section 1: Pending unconfirmed WeChat senders
        content += '<section><h2>待确认微信发言人</h2>'
        content += '<p>新消息到来时，未映射的微信发言人先按原昵称投递并进入待确认队列；确认实名与内/外部后，仅对后续消息生效，不改历史回执。</p>'
        if not pending:
            content += '<p>当前没有待确认微信发言人。</p>'
        else:
            contact_options = ''.join(
                f'<option value="{esc(c["id"])}">{esc(c["confirmed_name"])}（{"内部" if c["member_type"] == "internal" else "外部"}）</option>'
                for c in all_active
            )
            content += '<table><thead><tr><th>微信标识</th><th>最近昵称与群</th><th>累计消息</th><th>确认为新联系人 / 关联已有 / 忽略</th></tr></thead><tbody>'
            for p in pending:
                pid = str(p['id'])
                new_form = c_form(
                    'confirm_pending_new',
                    dict(user_id=user_id, pending_id=pid, request_id=uuid.uuid4()),
                    f'<label>实名<input name="confirmed_name" required maxlength="128" value="{esc(p["raw_nickname"])}"></label>'
                    '<label>人员类型<select name="member_type"><option value="internal">内部同事</option>'
                    '<option value="external" selected>外部联系人</option></select></label>'
                    '<label>备注<input name="notes" maxlength="512"></label>'
                    '<button>新建并确认</button>',
                )
                existing_form = ''
                if all_active:
                    existing_form = c_form(
                        'confirm_pending_existing',
                        dict(user_id=user_id, pending_id=pid, request_id=uuid.uuid4()),
                        f'<label>关联已有联系人<select name="contact_id">{contact_options}</select></label>'
                        '<button>关联到所选联系人</button>',
                    )
                ignore_form = c_form(
                    'ignore_pending',
                    dict(user_id=user_id, pending_id=pid),
                    reason('忽略原因') + '<button>忽略</button>',
                )
                content += (
                    f'<tr><td class="mono">{esc(p["wechat_sender_id"])}<br><small>源账号：{esc(p["source_account"] or "默认")}</small></td>'
                    f'<td>{esc(p["raw_nickname"] or "—")}<br><small class="mono">{esc(p["last_talker"] or "—")}</small></td>'
                    f'<td>{esc(p["message_count"])}<br><small>{esc(p["last_seen_at"])}</small></td>'
                    f'<td>{new_form}{existing_form}{ignore_form}</td></tr>'
                )
            content += '</tbody></table>'
        content += '</section>'

        # Section 2: Create contact
        content += '<section><h2>新建联系人（内部 / 外部标记）</h2>'
        if user['enabled']:
            content += c_form(
                'create_contact',
                dict(user_id=user_id, request_id=uuid.uuid4()),
                '<div class="grid">'
                '<label>实名<input name="confirmed_name" required maxlength="128"></label>'
                '<label>人员类型<select name="member_type"><option value="internal">内部同事（可关联飞书并拉群）</option>'
                '<option value="external">外部联系人（仅实名署名，禁止拉群）</option></select></label>'
                '<label>备注<input name="notes" maxlength="512"></label>'
                '<button>创建联系人</button></div>',
            )
        else:
            content += '<p>试用者已停用，不能新增联系人。</p>'
        content += '</section>'

        # Section 3: Owned-app Feishu Directory Lookup + Manual open_id Fallback
        content += '<section><h2>按所选托管飞书应用搜索通讯录匹配同事</h2>'
        content += '<p>仅使用当前试用者名下已启用的托管飞书应用身份查询通讯录；若应用未开通通讯录权限，可使用下方手工填写 open_id 兜底。</p>'
        if not active_apps:
            content += '<p>当前试用者暂无可用飞书应用，请先到 <a href="/admin/users/' + esc(user_id) + '/apps">飞书应用</a> 登记并启用应用。</p>'
        else:
            app_options = ''.join(
                f'<option value="{esc(a["id"])}"{" selected" if selected_app and str(a["id"]) == str(selected_app["id"]) else ""}>'
                f'{esc(a["display_name"])} ({esc(a["app_id"])})</option>'
                for a in active_apps
            )
            selected_app_id = str(selected_app['id']) if selected_app else ''
            content += (
                f'<form method="get" action="/admin/users/{esc(user_id)}/contacts">'
                '<input type="hidden" name="search" value="1">'
                '<div class="grid">'
                f'<label>托管飞书应用<select name="app_id">{app_options}</select></label>'
                f'<label>关键词（姓名/open_id）<input name="dir_q" value="{esc(dir_q)}" maxlength="128"></label>'
                f'<label>部门 ID<input name="dir_dept" value="{esc(dir_dept)}" maxlength="128"></label>'
                f'<label>手机号精确匹配<input name="dir_mobile" value="{esc(dir_mobile)}" maxlength="64"></label>'
                f'<label>邮箱精确匹配<input name="dir_email" value="{esc(dir_email)}" maxlength="128"></label>'
                '<button>搜索飞书通讯录</button></div></form>'
            )
            if selected_app and (search == '1' or dir_q or dir_mobile or dir_email):
                try:
                    dir_res = chats_svc.directory_search(
                        user_id, selected_app_id, query=dir_q, department_id=dir_dept or '0',
                        mobile=dir_mobile or None, email=dir_email or None,
                    )
                    if dir_res.get('permission_denied'):
                        scopes = ', '.join(dir_res.get('missing_scopes') or [])
                        content += (
                            f'<p class="danger">通讯录权限不足：{esc(dir_res.get("actionable_message", ""))}'
                            + (f' 缺失权限：{esc(scopes)}。' if scopes else '')
                            + ' 请使用下方「手工填写 open_id」完成关联。</p>'
                        )
                    elif not dir_res.get('candidates'):
                        content += '<p>未检索到匹配的同事候选人。</p>'
                    else:
                        internal_opts = ''.join(
                            f'<option value="{esc(c["id"])}">{esc(c["confirmed_name"])}</option>'
                            for c in internal_contacts
                        )
                        content += '<table><thead><tr><th>飞书姓名</th><th>open_id</th><th>部门 / 脱敏信息</th><th>关联到内部联系人</th></tr></thead><tbody>'
                        for cand in dir_res['candidates']:
                            link_ui = (
                                c_form(
                                    'link_feishu',
                                    dict(
                                        user_id=user_id,
                                        request_id=uuid.uuid4(),
                                        application_id=selected_app_id,
                                        feishu_open_id=cand['open_id'],
                                        feishu_name=cand['name'] or cand['en_name'],
                                        source='directory',
                                    ),
                                    f'<select name="contact_id">{internal_opts}</select> <button>确认关联</button>',
                                )
                                if internal_contacts else '<small>请先创建「内部同事」联系人</small>'
                            )
                            info_bits = []
                            if cand.get('department_ids'):
                                info_bits.append('部门：' + ','.join(cand['department_ids']))
                            if cand.get('masked_mobile'):
                                info_bits.append(cand['masked_mobile'])
                            if cand.get('masked_email'):
                                info_bits.append(cand['masked_email'])
                            content += (
                                f'<tr><td>{esc(cand["name"] or "—")} <small>{esc(cand["en_name"])}</small></td>'
                                f'<td class="mono">{esc(cand["open_id"])}</td>'
                                f'<td><small>{esc(" · ".join(info_bits) or "—")}</small></td>'
                                f'<td>{link_ui}</td></tr>'
                            )
                        content += '</tbody></table>'
                except StoreError as exc:
                    content += f'<p class="danger">通讯录查询失败（{esc(exc.code)}），可使用下方手工填写 open_id。</p>'

            # Manual fallback
            content += '<h3>手工填写 open_id 关联内部同事（无通讯录权限时可用）</h3>'
            if not internal_contacts:
                content += '<p>当前暂无标记为「内部同事」的联系人，请先新建或将联系人标为内部同事。</p>'
            else:
                internal_opts = ''.join(
                    f'<option value="{esc(c["id"])}">{esc(c["confirmed_name"])}</option>'
                    for c in internal_contacts
                )
                content += c_form(
                    'link_feishu',
                    dict(user_id=user_id, request_id=uuid.uuid4(), source='manual'),
                    '<div class="grid">'
                    f'<label>内部同事<select name="contact_id">{internal_opts}</select></label>'
                    f'<label>飞书应用<select name="application_id">{app_options}</select></label>'
                    '<label>Feishu open_id<input name="feishu_open_id" required maxlength="132" placeholder="ou_..."></label>'
                    '<label>飞书显示名（可选）<input name="feishu_name" maxlength="128"></label>'
                    '<button>手工关联 open_id</button></div>',
                )
        content += '</section>'

        # Section 4: Contacts list
        content += '<section><h2>联系人列表与身份关联</h2>'
        content += (
            f'<form method="get" action="/admin/users/{esc(user_id)}/contacts"><div class="grid">'
            f'<label>筛选名称/备注<input name="q" value="{esc(q)}" maxlength="128"></label>'
            f'<label><input type="checkbox" name="include_archived" value="true"{" checked" if include_archived else ""}> 显示已归档</label>'
            '<button>筛选</button></div></form>'
        )
        if not listed_contacts:
            content += '<p>暂无符合条件的联系人。</p>'
        else:
            content += '<table><thead><tr><th>联系人与类型</th><th>已关联微信 ID</th><th>已关联飞书同事</th><th>维护与归档</th></tr></thead><tbody>'
            for c in listed_contacts:
                cid = str(c['id'])
                is_internal = c['member_type'] == 'internal'
                badge = '<span class="badge">内部</span>' if is_internal else '<span class="badge badge-ext">外部</span>'
                arch_badge = ' <span class="badge badge-warn">已归档</span>' if c['archived'] else ''

                wx_html = ''
                for w in c['wechat_identities']:
                    wx_html += (
                        f'<div><span class="mono">{esc(w["wechat_sender_id"])}</span> '
                        f'<small>({esc(w["raw_nickname"] or "无昵称")} / {esc(w["source_account"] or "全部账号")})</small>'
                        + c_form(
                            'unlink_wechat',
                            dict(user_id=user_id, contact_id=cid, identity_id=str(w['id'])),
                            '<input name="reason" required maxlength="256" placeholder="解绑原因"> <button>解绑微信</button>',
                        )
                        + '</div>'
                    )
                if not c['archived'] and user['enabled']:
                    wx_html += c_form(
                        'link_wechat',
                        dict(user_id=user_id, contact_id=cid, request_id=uuid.uuid4()),
                        '<input name="wechat_sender_id" required maxlength="256" placeholder="微信 sender_wxid"> '
                        '<input name="source_account" maxlength="256" placeholder="源账号(可空)"> '
                        '<button>绑定微信ID</button>',
                    )

                fs_html = ''
                if not is_internal:
                    fs_html = '<small>外部联系人禁止绑定飞书同事或拉群</small>'
                else:
                    for f in c['feishu_identities']:
                        fs_html += (
                            f'<div><span class="mono">{esc(f["feishu_open_id"])}</span> '
                            f'<small>({esc(f["feishu_app_id"])} · {esc(f["feishu_name"] or f["source"])})</small>'
                            + c_form(
                                'unlink_feishu',
                                dict(user_id=user_id, contact_id=cid, identity_id=str(f['id'])),
                                '<input name="reason" required maxlength="256" placeholder="解绑原因"> <button>解绑飞书</button>',
                            )
                            + '</div>'
                        )
                    if not fs_html:
                        fs_html = '<small>未绑定飞书 open_id</small>'

                ops_html = ''
                if not c['archived'] and user['enabled']:
                    ops_html += c_form(
                        'update_contact',
                        dict(user_id=user_id, contact_id=cid, expected_revision=c['revision']),
                        f'<label>实名<input name="confirmed_name" required maxlength="128" value="{esc(c["confirmed_name"])}"></label>'
                        f'<label>类型<select name="member_type">'
                        f'<option value="internal"{" selected" if is_internal else ""}>内部</option>'
                        f'<option value="external"{" selected" if not is_internal else ""}>外部</option></select></label>'
                        f'<label>备注<input name="notes" maxlength="512" value="{esc(c["notes"])}"></label>'
                        '<button>更新联系人</button>',
                    )
                ops_html += c_form(
                    'archive_contact',
                    dict(user_id=user_id, contact_id=cid, expected_revision=c['revision'],
                         archived='false' if c['archived'] else 'true'),
                    reason('恢复原因' if c['archived'] else '归档原因')
                    + f'<button class="{"danger" if not c["archived"] else ""}">{"恢复" if c["archived"] else "归档"}</button>',
                )

                content += (
                    f'<tr><td><strong>{esc(c["confirmed_name"])}</strong> {badge}{arch_badge}'
                    f'<br><small>版本 {esc(c["revision"])} · {esc(c["notes"] or "无备注")}</small></td>'
                    f'<td>{wx_html or "—"}</td><td>{fs_html}</td><td>{ops_html}</td></tr>'
                )
            content += '</tbody></table>'
        content += '</section>'
        return HTMLResponse(shell(content, '人员与联系人'))

    @app.post('/admin/contacts/action', dependencies=[Depends(authenticate)])
    async def contacts_action(request: Request):
        try:
            value = await read_form(request, csrf)
            operation = value.pop('action', '')
            user_id = value.pop('user_id', '')
            notice = ''
            if operation == 'create_contact' and set(value) == {'request_id', 'confirmed_name', 'member_type', 'notes'}:
                await run_in_threadpool(contacts_svc.create, user_id, **value, actor=actor)
                notice = 'contact_created'
            elif operation == 'update_contact' and set(value) == {'contact_id', 'expected_revision', 'confirmed_name', 'member_type', 'notes'}:
                value['expected_revision'] = int(value['expected_revision'])
                await run_in_threadpool(contacts_svc.update, user_id, **value, actor=actor)
                notice = 'contact_updated'
            elif operation == 'archive_contact' and set(value) == {'contact_id', 'expected_revision', 'archived', 'reason'}:
                value['expected_revision'] = int(value['expected_revision'])
                archived = value.pop('archived') == 'true'
                await run_in_threadpool(contacts_svc.archive, user_id, archived=archived, **value, actor=actor)
                notice = 'contact_archived' if archived else 'contact_restored'
            elif operation == 'link_wechat' and set(value) == {'contact_id', 'request_id', 'wechat_sender_id', 'source_account'}:
                await run_in_threadpool(contacts_svc.link_wechat_identity, user_id, **value, actor=actor)
                notice = 'wechat_linked'
            elif operation == 'unlink_wechat' and set(value) == {'contact_id', 'identity_id', 'reason'}:
                await run_in_threadpool(contacts_svc.unlink_wechat_identity, user_id, **value, actor=actor)
                notice = 'wechat_unlinked'
            elif operation == 'link_feishu' and set(value) == {'request_id', 'contact_id', 'application_id', 'feishu_open_id', 'feishu_name', 'source'}:
                await run_in_threadpool(contacts_svc.link_feishu_identity, user_id, **value, actor=actor)
                notice = 'feishu_linked'
            elif operation == 'unlink_feishu' and set(value) == {'contact_id', 'identity_id', 'reason'}:
                await run_in_threadpool(contacts_svc.unlink_feishu_identity, user_id, **value, actor=actor)
                notice = 'feishu_unlinked'
            elif operation == 'confirm_pending_new' and set(value) == {'pending_id', 'request_id', 'confirmed_name', 'member_type', 'notes'}:
                await run_in_threadpool(contacts_svc.confirm_pending_sender, user_id, **value, actor=actor)
                notice = 'pending_confirmed'
            elif operation == 'confirm_pending_existing' and set(value) == {'pending_id', 'request_id', 'contact_id'}:
                await run_in_threadpool(contacts_svc.confirm_pending_sender, user_id, **value, actor=actor)
                notice = 'pending_confirmed'
            elif operation == 'ignore_pending' and set(value) == {'pending_id', 'reason'}:
                await run_in_threadpool(contacts_svc.ignore_pending_sender, user_id, **value, actor=actor)
                notice = 'pending_ignored'
            else:
                raise ProtocolError('Unknown action')
            qs = urllib.parse.urlencode({'notice': notice}) if notice else ''
            target = f'/admin/users/{user_id}/contacts' + (f'?{qs}' if qs else '')
            return RedirectResponse(target, status_code=303)
        except (ProtocolError, ValueError, UnicodeError):
            return HTMLResponse(
                shell('<section><h2>操作未完成</h2><p>请检查输入格式后再试。</p></section>', '人员与联系人'),
                status_code=422,
            )
        except StoreError as error:
            messages = dict(
                not_found='记录不存在或不属于所选试用者。',
                user_disabled='试用者已停用。',
                contact_conflict='请求与已有联系人记录冲突。',
                contact_changed='联系人版本已变化，请刷新后再操作。',
                contact_archived='已归档联系人不可修改或关联身份。',
                wechat_identity_conflict='该微信标识已关联其他联系人。',
                feishu_identity_conflict='该飞书 open_id 或应用关联已存在冲突。',
                external_contact_not_allowed='外部联系人禁止关联飞书同事身份或拉入飞书群。',
                application_removed='所选飞书应用已移除。',
                origin_forbidden='请求来源不匹配。',
                form_expired='表单已失效，请刷新页面。',
            )
            msg = messages.get(error.code, f'操作被拒绝（{error.code}）。')
            return HTMLResponse(
                shell(f'<section><h2>操作未完成</h2><p>{esc(msg)}</p></section>', '人员与联系人'),
                status_code=error.status,
            )
