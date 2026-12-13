"""Server-rendered CSP-safe Cloud Operations Overview UI and JSON/Diagnostics endpoints."""
from __future__ import annotations

import urllib.parse

from fastapi import Depends
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from cloud.admin_ui import esc, shell
from cloud.diagnostics import DiagnosticsService, mask_app_id
from cloud.enrollment import Enrollment
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError


def format_bytes(num_bytes: int | None) -> str:
    """Format byte counts for human operators."""
    if num_bytes is None:
        return '—'
    value = float(num_bytes)
    units = ('B', 'KiB', 'MiB', 'GiB', 'TiB')
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f'{int(value)} B'
    return f'{value:.1f} {units[idx]}'


def _status_badge(label: str, kind: str = 'info') -> str:
    cls = {
        'ok': 'badge badge-ok',
        'warn': 'badge badge-warn',
        'ext': 'badge badge-ext',
    }.get(kind, 'badge')
    return f'<span class="{cls}">{esc(label)}</span>'


def _device_badge(status: str) -> str:
    if status == 'active':
        return _status_badge('在线/活跃', 'ok')
    if status == 'offline':
        return _status_badge('离线/未联络', 'ext')
    return _status_badge('已停用', 'warn')


def _app_badge(state: str) -> str:
    if state == 'enabled':
        return _status_badge('已启用', 'ok')
    if state == 'disabled':
        return _status_badge('已停用', 'ext')
    return _status_badge('已移除', 'warn')


def _storage_badge(status: str) -> str:
    if status == 'healthy':
        return _status_badge('磁盘正常', 'ok')
    if status == 'low_space':
        return _status_badge('空间偏低', 'ext')
    if status == 'read_only':
        return _status_badge('只读不可写', 'warn')
    return _status_badge('存储不可用', 'warn')


def render_overview_page(
    overview_data: dict,
    *,
    users_list: list[dict] | None = None,
    selected_user_id: str | None = None,
    title: str = '运行总览与诊断',
) -> str:
    """Render a strictly CSP-safe (zero scripts, zero inline event handlers) overview HTML page."""
    observed_at = overview_data.get('observed_at') or '—'
    scope = overview_data.get('scope') or ('user' if selected_user_id else 'global')
    scoped_uid = overview_data.get('user_id') or selected_user_id
    users_summary = overview_data.get('users') or {}
    devices_summary = overview_data.get('devices') or {}
    apps_summary = overview_data.get('applications') or {}
    contacts_summary = overview_data.get('contacts') or {}
    bindings_summary = overview_data.get('bindings') or {}
    delivery_summary = overview_data.get('delivery') or {}
    media_summary = overview_data.get('media') or {}
    chat_creations = overview_data.get('chat_creations') or {}
    storage = overview_data.get('storage') or {}
    per_user = overview_data.get('per_user') or []

    qs = ('?' + urllib.parse.urlencode({'user_id': scoped_uid})) if scoped_uid else ''
    api_overview_href = f'/admin/api/overview{qs}'
    api_diag_href = f'/admin/api/diagnostics{qs}'
    api_diag_dl_href = (
        f'/admin/api/diagnostics?{urllib.parse.urlencode({"user_id": scoped_uid, "download": "true"})}'
        if scoped_uid else '/admin/api/diagnostics?download=true'
    )

    content = ''

    # Section 1: Observation header & scope selector
    scope_text = '单用户视图' if scope == 'user' else '全局运营视图'
    user_info = overview_data.get('user') or {}
    user_label = ''
    if scope == 'user' and scoped_uid:
        uname = user_info.get('display_name') or scoped_uid
        user_label = (
            f'<p>当前租户：<a href="/admin/users/{esc(scoped_uid)}">{esc(uname)}</a> '
            f'<span class="mono">({esc(scoped_uid)})</span> · '
            f'<a href="/admin/overview">返回全局总览</a></p>'
        )

    filter_form = ''
    if scope == 'global' and users_list is not None:
        opts = ['<option value="">全部试用者（全局）</option>']
        for u in users_list:
            uid = str(u['id'])
            sel = ' selected' if scoped_uid == uid else ''
            opts.append(f'<option value="{esc(uid)}"{sel}>{esc(u.get("display_name") or uid)} ({esc(uid[:8])})</option>')
        filter_form = (
            '<form method="get" action="/admin/overview"><div class="grid">'
            f'<label>按试用者筛选（严格隔离）<select name="user_id">{"".join(opts)}</select></label>'
            '<button>切换视图</button></div></form>'
        )

    content += (
        '<section>'
        f'<h2>{esc(scope_text)} {_status_badge("只读观测", "ok")}</h2>'
        f'{user_label}'
        f'<p>观测时间（UTC）：<span class="mono">{esc(observed_at)}</span>'
        f' · 环境：{esc(overview_data.get("environment") or "—")}'
        f' · 版本：<span class="mono">{esc(str(overview_data.get("release") or "—")[:12])}</span>'
        f' · 存档世代：<span class="mono">{esc(overview_data.get("generation") or "—")}</span></p>'
        f'<p><a href="{esc(api_overview_href)}">总览 JSON</a> · '
        f'<a href="{esc(api_diag_href)}">脱敏诊断包 JSON</a> · '
        f'<a href="{esc(api_diag_dl_href)}">下载脱敏诊断 JSON</a></p>'
        f'{filter_form}'
        '</section>'
    )

    # Section 2: Core KPI summary grid
    jobs_summary = delivery_summary.get('jobs') or {}
    parts_summary = delivery_summary.get('parts') or {}
    media_jobs = media_summary.get('jobs') or {}
    content += (
        '<section><h2>核心运行指标</h2>'
        f'<p><small>所有指标观测时间：{esc(observed_at)}。查询总览不会推进采集游标或触发状态修改。</small></p>'
        '<table><thead><tr><th>维度</th><th>核心计数</th><th>状态说明</th></tr></thead><tbody>'
        f'<tr><td>试用者</td><td>总数 {esc(users_summary.get("total", 0))} · 启用 {esc(users_summary.get("enabled", 0))} · 停用 {esc(users_summary.get("disabled", 0))}</td>'
        '<td>按试用者严格隔离设备、应用、联系人与投递记录</td></tr>'
        f'<tr><td>采集设备</td><td>已登记 {esc(devices_summary.get("enrolled", 0))} · 活跃 {esc(devices_summary.get("active", 0))} · 离线 {esc(devices_summary.get("offline", 0))} · 停用 {esc(devices_summary.get("disabled", 0))}</td>'
        f'<td>最近心跳：<span class="mono">{esc(devices_summary.get("last_heartbeat_at") or "尚无心跳")}</span>'
        f'（离线阈值 {esc(devices_summary.get("offline_threshold_seconds", 300))} 秒；离线不推断本机休眠或实时原因）</td></tr>'
        f'<tr><td>托管飞书应用</td><td>总数 {esc(apps_summary.get("total", 0))} · 启用 {esc(apps_summary.get("enabled", 0))} · 停用 {esc(apps_summary.get("disabled", 0))} · 移除 {esc(apps_summary.get("removed", 0))}</td>'
        f'<td>已做权限检查：{esc(apps_summary.get("checked", 0))}（仅展示掩码 App ID，严禁输出 Secret）</td></tr>'
        f'<tr><td>联系人与实名</td><td>活跃 {esc(contacts_summary.get("total", 0))}（内部 {esc(contacts_summary.get("internal", 0))} / 外部 {esc(contacts_summary.get("external", 0))}） · 待确认发言人 {esc(contacts_summary.get("pending_unconfirmed", 0))}</td>'
        f'<td>已归档 {esc(contacts_summary.get("archived", 0))} · 微信身份 {esc(contacts_summary.get("wechat_identities", 0))} · 飞书同事 {esc(contacts_summary.get("feishu_identities", 0))}</td></tr>'
        f'<tr><td>群绑定</td><td>总数 {esc(bindings_summary.get("total", 0))} · 采集启用 {esc(bindings_summary.get("collection_enabled", 0))} · 投递启用 {esc(bindings_summary.get("delivery_enabled", 0))}</td>'
        f'<td>已配目标群 {esc(bindings_summary.get("configured_target", 0))} · 待核对暂停 {esc(bindings_summary.get("paused_reconcile_required", 0))}</td></tr>'
        f'<tr><td>云端存档与飞书投递</td><td>已存档消息 {esc(delivery_summary.get("messages_archived", 0))} · 待投递 {esc(delivery_summary.get("queued", 0))} · 已投递分片 {esc(delivery_summary.get("sent", 0))} · 失败 {esc(delivery_summary.get("failed", 0))} · 待核对 {esc(delivery_summary.get("needs_reconcile", 0))}</td>'
        f'<td>作业总数 {esc(jobs_summary.get("total", 0))}（待传媒体 {esc(jobs_summary.get("awaiting_media", 0))}） · 分片总数 {esc(parts_summary.get("total", 0))} · 建群待核对 {esc(chat_creations.get("needs_reconcile", 0))}</td></tr>'
        f'<tr><td>富媒体与附件</td><td>已存档 {esc(media_summary.get("stored", 0))}（{esc(format_bytes(media_summary.get("stored_bytes", 0)))}） · 待上传 {esc(media_summary.get("awaiting_upload", 0))} · 仅缩略图 {esc(media_summary.get("thumbnail_only", 0))}</td>'
        f'<td>占位待排查作业 {esc(media_jobs.get("placeholder", 0))} · 缺失 {esc(media_summary.get("missing", 0))} · 超限 {esc(media_summary.get("too_large", 0))} · 失败 {esc(media_summary.get("failed", 0))}</td></tr>'
        '</tbody></table></section>'
    )

    # Section 3: Storage / capacity
    if storage.get('available'):
        storage_detail = (
            f'<p>{_storage_badge(storage.get("status", "unknown"))} '
            f'数据目录：<span class="mono">{esc(storage.get("path_label") or "data_dir")}</span> · '
            f'目录占用：{esc(format_bytes(storage.get("data_dir_bytes")))} · '
            f'磁盘可用：{esc(format_bytes(storage.get("free_bytes")))} / '
            f'总容量：{esc(format_bytes(storage.get("total_bytes")))} '
            f'（已用 {esc(storage.get("used_percent"))}%） · '
            f'可写：{"是" if storage.get("writable") else "否"}</p>'
        )
    else:
        storage_detail = (
            f'<p>{_storage_badge("unavailable")} 存储容量不可用（{esc(storage.get("error") or "storage_unavailable")}）</p>'
        )
    content += (
        '<section><h2>云端存储与容量状态</h2>'
        f'{storage_detail}'
        f'<p><small>容量观测时间：{esc(storage.get("observed_at") or observed_at)}</small></p>'
        '</section>'
    )

    # Section 4: Per-user breakdown (global scope only)
    if scope == 'global':
        if not per_user:
            content += '<section><h2>按试用者汇总</h2><p>暂无试用者记录。</p></section>'
        else:
            pu_rows = ''.join(
                f'<tr><td><a href="/admin/overview?user_id={esc(u["user_id"])}">{esc(u["display_name"] or u["user_id"])}</a>'
                f'<br><small class="mono">{esc(u["user_id"])}</small></td>'
                f'<td>{esc(u["devices_active"])}/{esc(u["devices_enrolled"])} 活跃（离线 {esc(u["devices_offline"])}）</td>'
                f'<td>{esc(u["apps_enabled"])}/{esc(u["apps_total"])}</td>'
                f'<td>内 {esc(u["contacts_internal"])} / 外 {esc(u["contacts_external"])} / 待确认 {esc(u["contacts_pending"])}</td>'
                f'<td>采集 {esc(u["bindings_collection_enabled"])} / 投递 {esc(u["bindings_delivery_enabled"])}（共 {esc(u["bindings_total"])}）</td>'
                f'<td>存档 {esc(u["messages_archived"])} · 待发 {esc(u["delivery_queued"])} · 已发 {esc(u["delivery_sent"])} · 失败 {esc(u["delivery_failed"])} · 待核对 {esc(u["delivery_needs_reconcile"])}</td></tr>'
                for u in per_user
            )
            content += (
                '<section><h2>按试用者汇总</h2>'
                '<table><thead><tr><th>试用者</th><th>设备</th><th>应用</th><th>联系人</th><th>绑定</th><th>消息与投递</th></tr></thead>'
                f'<tbody>{pu_rows}</tbody></table></section>'
            )

    # Section 5: Devices
    dev_items = devices_summary.get('items') or []
    content += '<section><h2>采集设备明细</h2>'
    if not dev_items:
        content += '<p>暂无已登记设备。</p>'
    else:
        dev_rows = ''.join(
            f'<tr><td class="mono">{esc(d["device_id"])}<br><small>{esc(d["source_account"])}</small></td>'
            f'<td>{esc(d["platform"])} · {esc(d["client_version"])}<br><small>授权版本 v{esc(d["auth_version"])}</small></td>'
            f'<td>{_device_badge(d["status"])}<br><small>{esc(d["status_note"])}</small></td>'
            f'<td class="mono">{esc(d["last_heartbeat_at"] or "—")}<br><small>来源：{esc(d["heartbeat_source"])}</small></td>'
            f'<td class="mono">{esc(d["observed_at"])}</td></tr>'
            for d in dev_items
        )
        content += (
            '<table><thead><tr><th>设备与源账号</th><th>平台与版本</th><th>状态</th><th>最近心跳</th><th>观测时间</th></tr></thead>'
            f'<tbody>{dev_rows}</tbody></table>'
        )
    content += '</section>'

    # Section 6: Owned Feishu Apps (masked app_id ONLY)
    app_items = apps_summary.get('items') or []
    content += '<section><h2>托管飞书应用（仅展示掩码 App ID）</h2>'
    if not app_items:
        content += '<p>暂无托管飞书应用。</p>'
    else:
        app_rows = ''.join(
            f'<tr><td><a href="/admin/users/{esc(a["user_id"])}/apps/{esc(a["application_id"])}">{esc(a["display_name"])}</a></td>'
            f'<td class="mono">{esc(a["masked_app_id"] or mask_app_id(a.get("app_id")) or "—")}</td>'
            f'<td>{_app_badge(a["state"])}</td>'
            f'<td>{"已配置凭据（脱敏）" if a.get("credential_configured") else "未配置"}</td>'
            f'<td class="mono">{esc(a.get("checked_at") or "未检查")}</td></tr>'
            for a in app_items
        )
        content += (
            '<table><thead><tr><th>应用显示名</th><th>掩码 App ID</th><th>状态</th><th>凭据状态</th><th>最近检查时间</th></tr></thead>'
            f'<tbody>{app_rows}</tbody></table>'
        )
    content += '</section>'

    # Section 7: Bindings & progress
    bind_items = bindings_summary.get('items') or []
    content += '<section><h2>群绑定与收发进度</h2>'
    if not bind_items:
        content += '<p>暂无群绑定配置。</p>'
    else:
        bind_rows = ''.join(
            f'<tr><td class="mono">{esc(b["talker"])}<br><small>{esc(b["binding_id"])}</small></td>'
            f'<td>采集：{"开启" if b["collection_enabled"] else "关闭"}<br>投递：{"开启" if b["delivery_enabled"] else "暂停"}'
            + (f'<br><small class="danger">暂停原因：{esc(b["pause_reason"])}</small>' if b.get('pause_reason') else '')
            + '</td>'
            f'<td class="mono">{esc(b.get("masked_target_app_id") or "—")}<br><small>{esc(b.get("target_chat_id") or "未配置目标群")}</small></td>'
            f'<td class="mono">seq={esc(b["last_sequence"])}, local_id={esc(b["last_local_id"])}<br><small>云端存档：{esc(b["archived_messages"])} 条</small></td>'
            f'<td class="mono">{esc(b.get("last_received_at") or "—")}</td></tr>'
            for b in bind_items
        )
        content += (
            '<table><thead><tr><th>源群与绑定</th><th>采集 / 投递开关</th><th>目标应用与群</th><th>同步边界与存档</th><th>最近入库时间</th></tr></thead>'
            f'<tbody>{bind_rows}</tbody></table>'
        )
    content += '</section>'

    # Section 8: Failure codes & Diagnostics note
    failure_codes = delivery_summary.get('failure_codes') or {}
    if failure_codes:
        fc_items = ''.join(f'<li><span class="mono">{esc(code)}</span>：{esc(cnt)}</li>' for code, cnt in failure_codes.items())
        fc_html = f'<ul>{fc_items}</ul>'
    else:
        fc_html = '<p>当前无投递失败或异常错误码。</p>'

    content += (
        '<section><h2>异常分类与脱敏诊断</h2>'
        f'{fc_html}'
        '<p><small>脱敏诊断导出会自动递归剥离 secret、token、password、cookie、authorization、content、text、body 等敏感字段与聊天正文，可直接用于外部排障。</small></p>'
        '</section>'
    )

    return shell(content, title)


def build_overview_response(diagnostics: DiagnosticsService, user_id: str | None = None) -> dict:
    """Return normalized overview payload for JSON endpoints."""
    uid = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
    return diagnostics.overview(user_id=uid)


def build_diagnostics_response(diagnostics: DiagnosticsService, user_id: str | None = None) -> dict:
    """Return sanitized diagnostics bundle payload for JSON endpoints."""
    uid = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
    return diagnostics.export_sanitized_bundle(user_id=uid)


def install(app, store, authenticate, diagnostics: DiagnosticsService | None = None):
    """Mount /admin/overview, /admin/api/overview, and /admin/api/diagnostics on a FastAPI app."""
    svc = diagnostics or DiagnosticsService(store)
    enrollment = Enrollment(store)

    @app.get('/admin/overview', response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    async def admin_overview(user_id: str | None = None):
        uid = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
        try:
            data = await run_in_threadpool(build_overview_response, svc, uid)
            users_list = None
            if uid is None:
                users_list = await run_in_threadpool(lambda: enrollment.users(limit=100)['users'])
            page_html = render_overview_page(data, users_list=users_list, selected_user_id=uid)
            return HTMLResponse(page_html)
        except ProtocolError:
            return HTMLResponse(
                shell('<section><h2>参数无效</h2><p>用户标识格式不正确，请返回总览重试。</p></section>', '运行总览与诊断'),
                status_code=422,
            )
        except StoreError as error:
            msg = '未找到指定的试用者。' if error.code == 'not_found' else f'无法加载运行总览（{error.code}）。'
            return HTMLResponse(
                shell(f'<section><h2>无法查看总览</h2><p>{esc(msg)}</p></section>', '运行总览与诊断'),
                status_code=error.status,
            )

    @app.get('/admin/api/overview', dependencies=[Depends(authenticate)])
    async def admin_api_overview(user_id: str | None = None):
        data = await run_in_threadpool(build_overview_response, svc, user_id)
        return jsonable_encoder(data)

    @app.get('/admin/api/diagnostics', dependencies=[Depends(authenticate)])
    async def admin_api_diagnostics(user_id: str | None = None, download: bool = False):
        bundle = await run_in_threadpool(build_diagnostics_response, svc, user_id)
        headers = {}
        if download:
            suffix = 'user' if (isinstance(user_id, str) and user_id.strip()) else 'global'
            headers['Content-Disposition'] = f'attachment; filename="w2f-diagnostics-{suffix}.json"'
        return JSONResponse(jsonable_encoder(bundle), headers=headers)
