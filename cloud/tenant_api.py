"""Explicit allowlist for the isolated self-hosted environment."""
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
import psycopg

from cloud.store import StoreError
from cloud.tenant_access import Tenant, TenantAccessStore
from cloud.tenant_preflight import ProbeTransport


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Invitation(Body):
    minutes: int = Field(default=15, ge=1, le=60)


class Quota(Body):
    app_limit: int = Field(ge=1, le=10)


class Login(Body):
    login: str = Field(pattern=r"^[a-z0-9_.-]{3,64}$")
    password: str = Field(min_length=1, max_length=256, repr=False)


class Redeem(Login):
    password: str = Field(min_length=12, max_length=256, repr=False)
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)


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


def create_tenant_app(settings):
    store = TenantAccessStore(settings)
    # Validate CI/production destination before accepting any credentials.
    ProbeTransport(settings.environment, None, settings.feishu_base_url)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    api = APIRouter(prefix="/api/v05")
    basic = HTTPBasic(auto_error=False)

    @app.middleware("http")
    async def protect(request, call_next):
        try:
            if request.scope["query_string"]:
                raise StoreError("invalid_request", 422)
            if request.url.path.startswith("/api/v05/") and request.method in ("POST", "PUT"):
                if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                    raise StoreError("json_required", 415)
                size = request.headers.get("content-length", "")
                if not size.isdigit() or len(size) > 5 or int(size) > 8192:
                    raise StoreError("invalid_size", 413)
            result = await call_next(request)
        except StoreError as exc:
            result = JSONResponse({"error": exc.code}, status_code=exc.status)
        except psycopg.Error:
            result = JSONResponse({"error": "storage_unavailable"}, status_code=503)
        except Exception:
            # Suppress untrusted parser/transport errors before the ASGI logger.
            result = JSONResponse({"error": "unavailable"}, status_code=503)
        result.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                               "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})
        return result

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"error": "invalid_request"}, status_code=422)

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        store.health()
        return {"status": "ok"}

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

    @management.get("/health")
    def health():
        return store.health()

    api.include_router(management)

    @api.post("/redeem")
    def redeem(body: Redeem):
        return store.redeem(body.code, body.login, body.password)

    @api.post("/login")
    def login(body: Login):
        return store.login(body.login, body.password)

    def current(request: Request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme != "Bearer" or len(token) != 43:
            raise StoreError("unauthorized", 401)
        with store.authenticated(token) as tenant:
            yield tenant

    # Commit or roll back before the response is emitted.
    Current = Annotated[Tenant, Depends(current, scope="function")]

    @api.get("/session")
    def session(tenant: Current):
        return {"tenant_id": tenant.id, "app_limit": tenant.app_limit}

    @api.delete("/session")
    def logout(tenant: Current):
        return tenant.logout()

    @api.delete("/sessions")
    def logout_all(tenant: Current):
        return tenant.logout(all_sessions=True)

    @api.get("/diagnostics")
    def diagnostics(tenant: Current):
        return tenant.diagnostics()

    @api.post("/apps")
    def register(body: Register, tenant: Current):
        return tenant.register(body.app_id, body.app_secret)

    @api.post("/apps/{item}/credentials")
    def rotate(item: UUID, body: Rotate, tenant: Current):
        return tenant.change(item, body.revision, secret=body.app_secret)

    @api.post("/apps/{item}/state")
    def state(item: UUID, body: State, tenant: Current):
        return tenant.change(item, body.revision, enabled=body.enabled)

    @api.post("/apps/{item}/preflight")
    def check(item: UUID, body: Check, tenant: Current):
        return tenant.preflight(item, body.email, body.confirm_side_effects)

    Kind = Literal["devices", "bindings", "apps"]

    @api.get("/{kind}")
    def resources(kind: Kind, tenant: Current):
        return tenant.resources(kind)

    @api.get("/{kind}/{item}")
    def detail(kind: Kind, item: UUID, tenant: Current):
        return tenant.resources(kind, item)

    app.include_router(api)
    return app
