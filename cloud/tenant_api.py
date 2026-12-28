"""Explicit allowlist for the isolated self-hosted environment."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import re
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
import psycopg

from cloud import tenant_browser as browser, tenant_console
from cloud import tenant_pairing as pairing, tenant_relay, tenant_schedule, tenant_media
from w2f_protocol.relay_media import PATH as MEDIA_PATH
from w2f_protocol.relay import API_PREFIX, HEADER, MAX_PARTS, PART_BYTES, PROTOCOL
from cloud.store import StoreError
from cloud.tenant_access import Tenant, TenantAccessStore
from cloud.tenant_preflight import ProbeTransport


SWEEP_SECONDS = 60


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Invitation(Body):
    minutes: int = Field(default=15, ge=1, le=60)


class Quota(Body):
    app_limit: int = Field(ge=1, le=10)


class Limit(Body):
    limited: bool


class Login(Body):
    login: str = Field(pattern=r"^[a-z0-9_.-]{3,64}$")
    password: str = Field(min_length=1, max_length=256, repr=False)


class Redeem(Login):
    password: str = Field(min_length=12, max_length=256, repr=False)
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)


class Erase(Body):
    confirm: Literal["清除本租户"]
    password: str = Field(min_length=1, max_length=256, repr=False)


class Credential(Body):
    app_secret: str = Field(pattern=r"^[!-~]{12,512}$", repr=False)


class Register(Credential):
    app_id: str = Field(pattern=r"^cli_[A-Za-z0-9_]{1,128}$")


class Rotate(Credential):
    revision: int = Field(ge=1)


class State(Body):
    revision: int = Field(ge=1)
    enabled: bool


class Check(Body):
    email: str | None = Field(default=None, pattern=r"^[^\s@]+@[^\s@]+$", max_length=254, repr=False)
    confirm_side_effects: bool = False


Reference = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Identifier = Annotated[UUID, Field(strict=False)]


class DeviceStatus(Body):
    account_ref: Reference


class MediaLeases(DeviceStatus):
    bindings: list[Identifier] = Field(min_length=1, max_length=128)


class RelayBinding(DeviceStatus):
    binding_id: Identifier
    source_ref: Reference


class Fragment(RelayBinding):
    event: Reference
    alias: Reference | None
    parent: Reference | None
    part: int = Field(ge=0, lt=MAX_PARTS)
    total: int = Field(ge=1, le=MAX_PARTS)
    expires: int = Field(ge=0, le=2**40)
    digest: Reference
    media_kind: Literal["image", "file"] | None = None
    media_expires: int | None = Field(default=None, ge=0, le=2**40)


class Media(RelayBinding):
    event: Reference
    media_kind: Literal["image", "file"]
    media_slot: Literal["original"]
    expires: int = Field(ge=0, le=2**40)
    digest: Reference


class Reject(Media):
    reason: Literal["media_corrupt", "media_oversize"]


class Original(Media):
    parent_message_id: str | None = Field(pattern=r"^om_[A-Za-z0-9_-]{1,128}$", repr=False)


class Submit(Fragment):
    text: str = Field(min_length=1, max_length=PART_BYTES, repr=False)


class Pair(DeviceStatus):
    pairing_id: Identifier
    code: str = Field(pattern=r"^[0-9]{6}$", repr=False)


class Selection(DeviceStatus):
    sources: list[Reference] = Field(max_length=10)


class SelectionTarget(Body):
    device_id: Identifier
    application_id: Identifier
    revision: int = Field(ge=1)
    source_ref: Reference
    confirmed: bool


class Binding(SelectionTarget):
    chat_id: str = Field(pattern=r"^oc_[a-zA-Z0-9_]{1,128}$")


class NewGroup(SelectionTarget):
    email: str = Field(pattern=r"^[^\s@]+@[^\s@]+$", max_length=254, repr=False)


class Renew(Body):
    confirmed: bool


class Pause(Body):
    paused: bool


def device_token(request: Request):
    value = request.headers.get("authorization", "")
    if not re.fullmatch(r"Device [a-zA-Z0-9_-]{43}", value):
        raise StoreError("device_unauthorized", 401)
    return value[7:]


def create_tenant_app(settings):
    store = TenantAccessStore(settings)
    store.serving = True
    admission = tenant_schedule.Admission()
    attempts = browser.Attempts()
    # Validate CI/production destination before accepting any credentials.
    ProbeTransport(settings.environment, None, settings.feishu_base_url)

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def sweep():
            while not stop.is_set():
                try:
                    await asyncio.to_thread(tenant_relay.cleanup, store)
                except (psycopg.Error, StoreError):
                    # Never log connection details. Retry on the next interval.
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=SWEEP_SECONDS)
                except TimeoutError:
                    continue

        task = asyncio.create_task(sweep())
        try:
            yield
        finally:
            stop.set()
            await task

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    api = APIRouter(prefix=API_PREFIX)
    basic = HTTPBasic(auto_error=False)

    @app.middleware("http")
    async def protect(request, call_next):
        try:
            if request.url.path.startswith(API_PREFIX + "/"):
                browser.protect(request)
            if request.scope["query_string"]:
                raise StoreError("invalid_request", 422)
            if request.url.path == MEDIA_PATH and request.method == "POST":
                if request.headers.get("content-type") != "application/octet-stream":
                    raise StoreError("binary_required", 415)
            elif request.url.path.startswith(API_PREFIX + "/") and request.method in ("POST", "PUT"):
                if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                    raise StoreError("json_required", 415)
                size = request.headers.get("content-length", "")
                if not size.isdigit() or len(size) > 5 or int(size) > 8192:
                    raise StoreError("invalid_size", 413)
            result = await call_next(request)
        except StoreError as exc:
            if browser.COOKIE in request.cookies and exc.code == "source_not_allowed":
                exc = StoreError("not_found", 404)
            result = JSONResponse({"error": exc.code}, status_code=exc.status)
        except psycopg.Error:
            result = JSONResponse({"error": "storage_unavailable"}, status_code=503)
        except Exception:
            # Suppress untrusted parser/transport errors before the ASGI logger.
            result = JSONResponse({"error": "unavailable"}, status_code=503)
        if result.status_code == 401 and browser.COOKIE in request.cookies and "authorization" not in request.headers:
            browser.forget(result)
        result.headers[HEADER] = PROTOCOL
        result.headers["Content-Security-Policy"] = browser.CSP
        result.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                               "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})
        return result

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"error": "invalid_request"}, status_code=422)

    assets = Path(__file__).with_name("console")

    @app.get("/console")
    @app.get("/console/admin")
    def console_page():
        return FileResponse(assets / "index.html")

    @app.get("/console/console.js")
    def script():
        return FileResponse(assets / "console.js", media_type="text/javascript")

    @app.get("/console/console.css")
    def styles():
        return FileResponse(assets / "console.css", media_type="text/css")

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        store.health()
        return {"status": "ok", "api": API_PREFIX, "protocol": PROTOCOL}

    def admin(request: Request, credentials: HTTPBasicCredentials | None = Depends(basic)):
        if not credentials:
            raise StoreError("unauthorized", 401)
        user = secrets.compare_digest(settings.admin_user.encode(), credentials.username.encode())
        password = secrets.compare_digest(settings.admin_password.encode(), credentials.password.encode())
        if not (user and password):
            raise StoreError("unauthorized", 401)
        if request.method != "GET" and request.headers.get("x-w2f-admin") != "1":
            raise StoreError("admin_header_required", 403)

    management = APIRouter(prefix="/admin", dependencies=[Depends(admin)])

    @management.post("/invitations")
    def invite(body: Invitation):
        return store.invite(body.minutes)

    @management.get("/invitations")
    def invitations():
        return store.invitations()

    @management.delete("/invitations/{item}")
    def revoke_invitation(item: UUID):
        return store.revoke_invitation(item)

    @management.get("/quotas")
    def quotas():
        return store.quotas()

    @management.put("/quotas/{item}")
    def quota(item: UUID, body: Quota):
        return store.set_quota(item, body.app_limit)

    @management.put("/limits/{item}")
    def limit(item: UUID, body: Limit):
        return store.set_limit(item, body.limited)

    @management.get("/health")
    def health():
        return store.health()

    api.include_router(management)

    @api.get("/browser")
    def boot(request: Request, response: Response):
        return browser.boot(store, request, response)

    @api.post("/redeem")
    def redeem(body: Redeem, request: Request, response: Response):
        attempts.check(request, body.login)
        return browser.session(request, response, store.redeem(body.code, body.login, body.password))

    @api.post("/login")
    def login(body: Login, request: Request, response: Response):
        attempts.check(request, body.login)
        return browser.session(request, response, store.login(body.login, body.password))

    def current(request: Request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if browser.COOKIE in request.cookies:
            scheme, token = "Bearer", request.cookies[browser.COOKIE]
        if scheme != "Bearer" or len(token) != 43:
            raise StoreError("unauthorized", 401)
        with store.authenticated(token) as tenant:
            yield tenant

    # Commit or roll back before the response is emitted.
    Current = Annotated[Tenant, Depends(current, scope="function")]

    @api.get("/session")
    def session(tenant: Current, request: Request):
        data = {"tenant_id": tenant.id, "app_limit": tenant.app_limit, "binding_minutes": settings.binding_minutes}
        if token := request.cookies.get(browser.COOKIE):
            data["csrf"] = browser.csrf(token)
        return data

    @api.delete("/session")
    def logout(tenant: Current, response: Response):
        browser.forget(response)
        return tenant.logout()

    @api.delete("/sessions")
    def logout_all(tenant: Current, response: Response):
        browser.forget(response)
        return tenant.logout(all_sessions=True)

    @api.post("/account/erase")
    def erase(body: Erase, tenant: Current, request: Request, response: Response):
        attempts.check(request, str(tenant.id))
        result = tenant_console.erase(tenant, body.password)
        browser.forget(response)
        return result

    @api.get("/delivery")
    def delivery(tenant: Current):
        return tenant_console.delivery(tenant)


    @api.get("/diagnostics")
    def diagnostics(tenant: Current):
        return tenant.diagnostics()

    @api.post("/apps")
    def register(body: Register, tenant: Current):
        return tenant.register(body.app_id, body.app_secret)

    @api.delete("/apps/{item}")
    def remove_app(item: UUID, tenant: Current):
        return tenant_console.remove_app(tenant, item)

    @api.post("/apps/{item}/credentials")
    def rotate(item: UUID, body: Rotate, tenant: Current):
        return tenant.change(item, body.revision, secret=body.app_secret)

    @api.post("/apps/{item}/state")
    def state(item: UUID, body: State, tenant: Current):
        return tenant.change(item, body.revision, enabled=body.enabled)

    @api.post("/apps/{item}/preflight")
    def check(item: UUID, body: Check, tenant: Current):
        return tenant.preflight(item, body.email, body.confirm_side_effects)

    @api.post("/pairings")
    def issue(body: Body, tenant: Current):
        return pairing.issue(tenant)

    @api.delete("/pairings/{item}")
    def cancel(item: UUID, tenant: Current):
        return pairing.cancel(tenant, item)

    @api.post("/pair")
    def pair(body: Pair, token=Depends(device_token)):
        return pairing.redeem(store, token, body.pairing_id, body.code, body.account_ref)

    @api.delete("/device")
    def revoke_device(token=Depends(device_token)):
        return pairing.sync(store, token, None)

    @api.post("/device/status")
    def device_status(body: DeviceStatus, token=Depends(device_token)):
        return pairing.sync(store, token, body.account_ref)

    @api.post("/device/relay/snapshot")
    async def snapshot(body: DeviceStatus, token=Depends(device_token)):
        return await admission.read(pairing.relay_snapshot, store, token, body.account_ref)

    @api.post("/device/relay/check")
    async def check_target(body: RelayBinding, token=Depends(device_token)):
        return await tenant_relay.process(store, admission, token, body.model_dump(mode="json"))

    @api.post("/device/relay/status")
    async def relay_status(body: Fragment, token=Depends(device_token)):
        return await tenant_relay.process(store, admission, token, body.model_dump(mode="json", exclude_unset=True))

    @api.post("/device/relay")
    async def relay_submit(body: Submit, token=Depends(device_token)):
        return await tenant_relay.process(store, admission, token, body.model_dump(mode="json", exclude_unset=True))

    @api.post("/device/relay/media/retired")
    async def media_retired(body: MediaLeases, token=Depends(device_token)):
        return await admission.read(pairing.retired, store, token, body.account_ref, body.bindings)

    @api.post("/device/relay/media/status")
    async def media_status(body: Media, token=Depends(device_token)):
        return await admission.read(tenant_media.status, store, token, body.model_dump(mode="json"))

    @api.post("/device/relay/media/reject")
    async def media_reject(body: Reject, token=Depends(device_token)):
        return await admission.read(tenant_media.status, store, token, body.model_dump(mode="json"))

    @api.post("/device/relay/media")
    async def media_submit(request: Request, token=Depends(device_token)):
        return await tenant_media.process(store, admission, token, request, Original)

    @api.put("/device/sources")
    def select(body: Selection, token=Depends(device_token)):
        if len(set(body.sources)) != len(body.sources):
            raise StoreError("invalid_request", 422)
        return pairing.sync(store, token, body.account_ref, body.sources)

    @api.get("/devices/{item}/sources")
    def sources(item: UUID, tenant: Current):
        return pairing.sources(tenant, item)

    @api.delete("/devices/{item}")
    def disable(item: UUID, tenant: Current):
        return pairing.disable(tenant.db, tenant.id, item)

    @api.post("/bindings/create")
    def create_group(body: NewGroup, tenant: Current):
        if not body.confirmed:
            raise StoreError("confirmation_required", 422)
        return tenant_console.create_target(tenant, body)

    @api.post("/bindings/{item}/state")
    def pause(item: UUID, body: Pause, tenant: Current):
        return tenant_console.set_state(tenant, item, paused=body.paused)

    @api.post("/bindings/{item}/renew")
    def renew(item: UUID, body: Renew, tenant: Current):
        if not body.confirmed:
            raise StoreError("confirmation_required", 422)
        return tenant_console.set_state(tenant, item, renew=True)

    @api.post("/bindings")
    def bind(body: Binding, tenant: Current):
        if not body.confirmed:
            raise StoreError("confirmation_required", 422)
        return pairing.bind(tenant, body.device_id, body.source_ref, body.application_id,
                            body.revision, body.chat_id)

    @api.delete("/bindings/{item}")
    def unbind(item: UUID, tenant: Current):
        return pairing.unbind(tenant, item)

    Kind = Literal["devices", "bindings", "apps"]

    @api.get("/{kind}")
    def resources(kind: Kind, tenant: Current):
        return tenant.resources(kind)

    @api.get("/{kind}/{item}")
    def detail(kind: Kind, item: UUID, tenant: Current):
        return tenant.resources(kind, item)

    app.include_router(api)
    return app
