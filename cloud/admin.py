"""Cloud administrator routes, separate from the local single-machine manager."""
import json

from fastapi import Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from cloud.applications import Applications
from cloud.chats import Chats
from cloud.contacts import Contacts
from cloud.enrollment import Enrollment
from cloud.media import MediaService
from cloud.store import StoreError
from w2f_protocol.ingest import ProtocolError


def check_origin(request):
    origin = request.headers.get('origin')
    if origin and origin.rstrip('/') != 'https://'+request.headers.get('host',''):
        raise StoreError('origin_forbidden')


async def read_body(request):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>16384:
            raise ProtocolError('Request too large')
    return raw


async def body(request, keys, administrator=False):
    if administrator:
        check_origin(request)
    if request.headers.get('content-type','').split(';')[0] != 'application/json':
        raise ProtocolError('JSON required')
    raw = await read_body(request)
    try:
        value = json.loads(raw)
    except (ValueError,UnicodeError,RecursionError):
        raise ProtocolError('Invalid JSON') from None
    if not isinstance(value,dict) or set(value) != set(keys):
        raise ProtocolError('Unexpected fields')
    return value


async def body_with_optional(request, required_keys, optional_keys=(), administrator=False):
    if administrator:
        check_origin(request)
    if request.headers.get('content-type','').split(';')[0] != 'application/json':
        raise ProtocolError('JSON required')
    raw = await read_body(request)
    try:
        value = json.loads(raw)
    except (ValueError,UnicodeError,RecursionError):
        raise ProtocolError('Invalid JSON') from None
    required = set(required_keys)
    allowed = required | set(optional_keys)
    if not isinstance(value,dict) or not required <= set(value) or not set(value) <= allowed:
        raise ProtocolError('Unexpected fields')
    return value


def install(app, store, authenticate):
    enrollment = Enrollment(store)
    applications = Applications(store)
    contacts = Contacts(store)
    chats = Chats(store)
    media_svc = MediaService(store)

    @app.get('/api/admin/users/{user_id}/apps',dependencies=[Depends(authenticate)])
    def apps(user_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(applications.list(user_id,after,limit))

    @app.post('/api/admin/users/{user_id}/apps',dependencies=[Depends(authenticate)])
    async def create_app(user_id: str, request: Request):
        value=await body(request,('request_id','app_id','app_secret','display_name'),True)
        return jsonable_encoder(await run_in_threadpool(applications.create,user_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/apps/{application_id}',dependencies=[Depends(authenticate)])
    def application(user_id: str, application_id: str):
        return jsonable_encoder(applications.get(user_id,application_id))

    @app.post('/api/admin/users/{user_id}/apps/{application_id}/check',dependencies=[Depends(authenticate)])
    async def check_app(user_id: str, application_id: str, request: Request):
        await body(request,(),True)
        return jsonable_encoder(await run_in_threadpool(applications.check,user_id,application_id,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/apps/{application_id}/credentials',dependencies=[Depends(authenticate)])
    async def update_app(user_id: str, application_id: str, request: Request):
        value=await body(request,('expected_revision','app_secret','display_name'),True)
        return jsonable_encoder(await run_in_threadpool(applications.update,user_id,application_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/apps/{application_id}/state',dependencies=[Depends(authenticate)])
    async def app_state(user_id: str, application_id: str, request: Request):
        value=await body(request,('action','expected_revision','reason'),True)
        return jsonable_encoder(await run_in_threadpool(applications.state,user_id,application_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/apps/{application_id}/bindings',dependencies=[Depends(authenticate)])
    def app_bindings(user_id: str, application_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(applications.bindings(user_id,application_id,after,limit))

    @app.get('/api/admin/users',dependencies=[Depends(authenticate)])
    def users(after: str | None = None, limit: int = 50):
        return jsonable_encoder(enrollment.users(after,limit))

    @app.post('/api/admin/users',dependencies=[Depends(authenticate)])
    async def create_user(request: Request):
        value = await body(request,('request_id','display_name'),True)
        return jsonable_encoder(await run_in_threadpool(enrollment.create_user,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}',dependencies=[Depends(authenticate)])
    def user(user_id: str):
        return jsonable_encoder(enrollment.user(user_id))

    @app.get('/api/admin/users/{user_id}/devices',dependencies=[Depends(authenticate)])
    def devices(user_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(enrollment.devices(user_id,after,limit))

    @app.get('/api/admin/users/{user_id}/codes',dependencies=[Depends(authenticate)])
    def codes(user_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(enrollment.codes(user_id,after,limit))

    @app.post('/api/admin/users/{user_id}/codes',dependencies=[Depends(authenticate)])
    async def create_code(user_id: str, request: Request):
        value = await body(request,('request_id',),True)
        return jsonable_encoder(await run_in_threadpool(enrollment.create_code,user_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/codes/{code_id}/revoke',dependencies=[Depends(authenticate)])
    async def revoke_code(user_id: str, code_id: str, request: Request):
        value = await body(request,('reason',),True)
        return jsonable_encoder(await run_in_threadpool(enrollment.revoke_code,user_id,code_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/disable',dependencies=[Depends(authenticate)])
    async def disable_user(user_id: str, request: Request):
        value = await body(request,('reason',),True)
        return await run_in_threadpool(enrollment.disable,'user',user_id,user_id,**value,actor=store.settings.admin_user)

    @app.post('/api/admin/users/{user_id}/devices/{device_id}/disable',dependencies=[Depends(authenticate)])
    async def disable_device(user_id: str, device_id: str, request: Request):
        value = await body(request,('reason',),True)
        return await run_in_threadpool(enrollment.disable,'device',user_id,device_id,**value,actor=store.settings.admin_user)

    @app.get('/api/admin/users/{user_id}/audit',dependencies=[Depends(authenticate)])
    def history(user_id: str, after: int = 0, limit: int = 50):
        return jsonable_encoder(enrollment.history(user_id,after,limit))

    @app.get('/api/admin/users/{user_id}/contacts',dependencies=[Depends(authenticate)])
    def list_contacts(user_id: str, member_type: str | None = None, include_archived: bool = False,
                      query: str | None = None, after: str | None = None, limit: int = 50):
        return jsonable_encoder(contacts.list(user_id,member_type,include_archived,query,after,limit))

    @app.post('/api/admin/users/{user_id}/contacts',dependencies=[Depends(authenticate)])
    async def create_contact(user_id: str, request: Request):
        value = await body_with_optional(request,('request_id','confirmed_name','member_type'),('notes',),True)
        return jsonable_encoder(await run_in_threadpool(contacts.create,user_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/contacts/{contact_id}',dependencies=[Depends(authenticate)])
    def get_contact(user_id: str, contact_id: str):
        return jsonable_encoder(contacts.get(user_id,contact_id))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}',dependencies=[Depends(authenticate)])
    async def update_contact(user_id: str, contact_id: str, request: Request):
        value = await body_with_optional(request,('expected_revision','confirmed_name','member_type'),('notes',),True)
        return jsonable_encoder(await run_in_threadpool(contacts.update,user_id,contact_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}/archive',dependencies=[Depends(authenticate)])
    async def archive_contact(user_id: str, contact_id: str, request: Request):
        value = await body(request,('expected_revision','archived','reason'),True)
        return jsonable_encoder(await run_in_threadpool(contacts.archive,user_id,contact_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}/wechat',dependencies=[Depends(authenticate)])
    async def link_contact_wechat(user_id: str, contact_id: str, request: Request):
        value = await body_with_optional(request,('request_id','wechat_sender_id'),('raw_nickname','talker','source_account'),True)
        return jsonable_encoder(await run_in_threadpool(contacts.link_wechat_identity,user_id,contact_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}/wechat/{identity_id}/unlink',dependencies=[Depends(authenticate)])
    async def unlink_contact_wechat(user_id: str, contact_id: str, identity_id: str, request: Request):
        value = await body(request,('reason',),True)
        return jsonable_encoder(await run_in_threadpool(contacts.unlink_wechat_identity,user_id,contact_id,identity_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}/feishu',dependencies=[Depends(authenticate)])
    async def link_contact_feishu(user_id: str, contact_id: str, request: Request):
        value = await body_with_optional(request,('request_id','application_id','feishu_open_id'),('feishu_name','source'),True)
        return jsonable_encoder(await run_in_threadpool(contacts.link_feishu_identity,user_id,contact_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/contacts/{contact_id}/feishu/{identity_id}/unlink',dependencies=[Depends(authenticate)])
    async def unlink_contact_feishu(user_id: str, contact_id: str, identity_id: str, request: Request):
        value = await body(request,('reason',),True)
        return jsonable_encoder(await run_in_threadpool(contacts.unlink_feishu_identity,user_id,contact_id,identity_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/pending-senders',dependencies=[Depends(authenticate)])
    def list_pending_senders(user_id: str, status: str = 'pending', after: str | None = None, limit: int = 50):
        return jsonable_encoder(contacts.list_pending_senders(user_id,status,after,limit))

    @app.post('/api/admin/users/{user_id}/pending-senders/{pending_id}/confirm',dependencies=[Depends(authenticate)])
    async def confirm_pending_sender(user_id: str, pending_id: str, request: Request):
        value = await body_with_optional(request,('request_id',),('contact_id','confirmed_name','member_type','notes'),True)
        return jsonable_encoder(await run_in_threadpool(contacts.confirm_pending_sender,user_id,pending_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/pending-senders/{pending_id}/ignore',dependencies=[Depends(authenticate)])
    async def ignore_pending_sender(user_id: str, pending_id: str, request: Request):
        value = await body(request,('reason',),True)
        return jsonable_encoder(await run_in_threadpool(contacts.ignore_pending_sender,user_id,pending_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/apps/{application_id}/directory',dependencies=[Depends(authenticate)])
    async def directory_lookup(user_id: str, application_id: str, query: str = '', department_id: str = '0',
                               mobile: str | None = None, email: str | None = None, limit: int = 50):
        return jsonable_encoder(await run_in_threadpool(chats.directory_search,user_id,application_id,query,department_id,mobile,email,limit))

    @app.get('/api/admin/users/{user_id}/apps/{application_id}/chats',dependencies=[Depends(authenticate)])
    async def app_chats(user_id: str, application_id: str, query: str = '', page_token: str | None = None, page_size: int = 20):
        return jsonable_encoder(await run_in_threadpool(chats.list_chats,user_id,application_id,query,page_token,page_size))

    @app.get('/api/admin/users/{user_id}/apps/{application_id}/chats/{chat_id}',dependencies=[Depends(authenticate)])
    async def app_chat_detail(user_id: str, application_id: str, chat_id: str):
        return jsonable_encoder(await run_in_threadpool(chats.inspect_chat,user_id,application_id,chat_id))

    @app.post('/api/admin/users/{user_id}/apps/{application_id}/chats/create',dependencies=[Depends(authenticate)])
    async def create_app_chat(user_id: str, application_id: str, request: Request):
        value = await body_with_optional(request,('request_id','chat_name'),('description','contact_ids','member_open_ids','owner_contact_id','owner_open_id'),True)
        result = await run_in_threadpool(chats.create_chat,user_id,application_id,**value,actor=store.settings.admin_user)
        return JSONResponse(jsonable_encoder(result),status_code=202 if result.get('status')=='needs_reconcile' else 200)

    @app.post('/api/admin/users/{user_id}/apps/{application_id}/chats/{chat_id}/members',dependencies=[Depends(authenticate)])
    async def add_app_chat_members(user_id: str, application_id: str, chat_id: str, request: Request):
        value = await body_with_optional(request,(),('contact_ids','member_open_ids'),True)
        return jsonable_encoder(await run_in_threadpool(chats.pull_members,user_id,application_id,chat_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/chat-creations',dependencies=[Depends(authenticate)])
    def list_chat_creations(user_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(chats.list_creations(user_id,after,limit))

    @app.get('/api/admin/users/{user_id}/chat-creations/{creation_id}',dependencies=[Depends(authenticate)])
    def get_chat_creation(user_id: str, creation_id: str):
        return jsonable_encoder(chats.get_creation(user_id,creation_id))

    @app.post('/api/admin/users/{user_id}/chat-creations/{creation_id}/reconcile',dependencies=[Depends(authenticate)])
    async def reconcile_chat_creation(user_id: str, creation_id: str, request: Request):
        value = await body(request,('chat_id','reason'),True)
        return jsonable_encoder(await run_in_threadpool(chats.reconcile_creation,user_id,creation_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/bindings',dependencies=[Depends(authenticate)])
    def list_bindings(user_id: str, after: str | None = None, limit: int = 50):
        return jsonable_encoder(chats.list_bindings(user_id,after,limit))

    @app.post('/api/admin/users/{user_id}/bindings',dependencies=[Depends(authenticate)])
    async def configure_binding(user_id: str, request: Request):
        value = await body_with_optional(request,('request_id','device_id','talker','application_id','chat_id'),
                                         ('binding_id','stream_id','verify_target','enable_delivery'),True)
        return jsonable_encoder(await run_in_threadpool(chats.bind_group,user_id,**value,actor=store.settings.admin_user))

    @app.post('/api/admin/users/{user_id}/bindings/{binding_id}/delivery',dependencies=[Depends(authenticate)])
    async def toggle_binding_delivery(user_id: str, binding_id: str, request: Request):
        value = await body(request,('enabled','reason'),True)
        return jsonable_encoder(await run_in_threadpool(chats.set_binding_delivery,user_id,binding_id,**value,actor=store.settings.admin_user))

    @app.get('/api/admin/users/{user_id}/messages',dependencies=[Depends(authenticate)])
    def list_user_messages(user_id: str, binding_id: str | None = None, limit: int = 50):
        return jsonable_encoder(media_svc.list_user_messages(user_id, binding_id, limit))

    @app.get('/api/admin/users/{user_id}/media',dependencies=[Depends(authenticate)])
    def list_user_media(user_id: str, event_id: str | None = None, status: str | None = None, limit: int = 50):
        return jsonable_encoder(media_svc.list_user_media(user_id, event_id, status, limit))

    @app.get('/api/admin/users/{user_id}/media/{media_id}/content',dependencies=[Depends(authenticate)])
    def get_user_media_content(user_id: str, media_id: str):
        from cloud.app import content_disposition_attachment
        data, content_type, filename = media_svc.get_user_media_content(user_id, media_id)
        return Response(
            content=data,
            media_type=content_type,
            headers={'Content-Disposition': content_disposition_attachment(filename)},
        )

    @app.get('/api/admin/users/{user_id}/media-jobs',dependencies=[Depends(authenticate)])
    def list_user_media_jobs(user_id: str, status: str | None = None, limit: int = 50):
        return jsonable_encoder(media_svc.list_user_media_jobs(user_id, status, limit))

    @app.post('/api/v1/enrollments')
    async def register(request: Request):
        value = await body(request,('code','device_id','source_account','token','client_version','platform'))
        return jsonable_encoder(await run_in_threadpool(enrollment.enroll,**value))

    @app.get('/api/v1/enrollment')
    def registration(request: Request):
        authorization = request.headers.get('authorization','')
        if not authorization.startswith('Bearer '):
            raise StoreError('unauthorized',401)
        return jsonable_encoder(enrollment.registration(authorization[7:]))
