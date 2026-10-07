"""Cloud administrator routes, separate from the local single-machine manager."""
import json

from fastapi import Depends, Request
from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool

from cloud.enrollment import Enrollment
from cloud.applications import Applications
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


def install(app, store, authenticate):
    enrollment = Enrollment(store)
    applications = Applications(store)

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
