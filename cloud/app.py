"""Cloud deployment entry point; never imports the single-machine runtime."""
from __future__ import annotations

from dataclasses import dataclass, field
import html
import os
from pathlib import Path
import secrets
import tempfile
import urllib.parse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import psycopg
import json

from cloud.media import MediaService, get_max_media_bytes
from cloud.store import LEGACY_READY, Store, StoreError
from w2f_protocol.ingest import MAX_BODY, ProtocolError


def content_disposition_attachment(filename: str) -> str:
    ascii_name = filename.encode('ascii', 'ignore').decode('ascii').strip(' ."') or 'attachment.bin'
    encoded = urllib.parse.quote(filename, safe='')
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


@dataclass(frozen=True)
class Settings:
    environment: str
    release: str
    data_dir: Path
    admin_user: str
    admin_password: str = field(repr=False)
    database_password: str = field(repr=False)
    database_host: str = "db"
    database_port: int = 5432
    master_key_file: Path | None = None
    feishu_base_url: str = "https://open.feishu.cn"
    binding_minutes: int = 24 * 60

    def __post_init__(self):
        if type(self.binding_minutes) is not int or not 1 <= self.binding_minutes <= 24 * 60:
            raise ValueError("W2F_BINDING_MINUTES must be an integer from 1 to 1440")

    @property
    def tenant_mode(self):
        return self.environment in {"v050-selfhost", "v050-ci"}

    @classmethod
    def from_env(cls, role="api") -> "Settings":
        environment = os.environ["W2F_CLOUD_ENVIRONMENT"]
        tenant = environment in {"v050-selfhost", "v050-ci"}
        if tenant and role != "api":
            raise ValueError("Legacy processes are disabled in tenant mode")
        if tenant and not os.environ.get("W2F_MASTER_KEY_FILE"):
            raise ValueError("A separate tenant master key file is required")
        if not tenant and environment not in {"v040-local", "v040-ci", "v040-prototype"}:
            raise ValueError("An explicit cloud environment is required")
        data_dir = Path(os.environ["W2F_CLOUD_DATA_DIR"])
        if not data_dir.is_absolute() or data_dir.resolve() in {Path.home(), Path("/")}:
            raise ValueError("A dedicated data directory is required")
        data_dir = data_dir.resolve()
        passwords = [Path(os.environ[name]).read_text().strip() for name in
                     (("W2F_DATABASE_PASSWORD_FILE",) if role == "sender" else ("W2F_ADMIN_PASSWORD_FILE", "W2F_DATABASE_PASSWORD_FILE"))]
        if any(len(password) < 24 for password in passwords):
            raise ValueError("Dedicated passwords must contain at least 24 characters")
        if role == "sender":
            passwords.insert(0, "")
        options = {}
        if tenant and "W2F_BINDING_MINUTES" in os.environ:
            minutes = os.environ["W2F_BINDING_MINUTES"]
            if not minutes.isascii() or not minutes.isdigit() or len(minutes) > 4:
                raise ValueError("Invalid W2F_BINDING_MINUTES")
            options["binding_minutes"] = int(minutes)
        return cls(environment, os.environ.get("W2F_RELEASE", "local"), data_dir,
                   os.environ.get("W2F_ADMIN_USER", "admin"), *passwords,
                   os.environ.get("W2F_DATABASE_HOST", "db"),
                   int(os.environ.get("W2F_DATABASE_PORT", "5432")),
                   Path(os.environ["W2F_MASTER_KEY_FILE"]) if tenant else None,
                   os.environ.get("W2F_FEISHU_BASE_URL", "https://open.feishu.cn"), **options)


def check_dependencies(settings: Settings) -> None:
    with psycopg.connect(host=settings.database_host, port=settings.database_port,
                        dbname="w2f", user="w2f", password=settings.database_password,
                        connect_timeout=3, options="-c statement_timeout=3000") as connection:
        if not connection.execute(LEGACY_READY).fetchone():
            raise StoreError("incompatible_database", 503)
    # Test the actual writable mount, not just the existence of its directory.
    with tempfile.TemporaryFile(dir=settings.data_dir) as probe:
        probe.write(b"w2f-ready")
        probe.flush()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if settings.tenant_mode:
        from cloud.tenant_api import create_tenant_app
        return create_tenant_app(settings)
    app = FastAPI(title="W2F cloud", docs_url=None, redoc_url=None, openapi_url=None)
    basic = HTTPBasic()
    store = Store(settings)
    store.serving = True
    media_svc = MediaService(store)

    def device_token(request: Request):
        authorization = request.headers.get('authorization', '')
        if not authorization.startswith('Bearer '):
            raise HTTPException(401, 'Device authentication required')
        return authorization[7:]

    @app.exception_handler(StoreError)
    async def store_error(request, error):
        payload = {'error': error.code}
        if error.details:
            payload.update(error.details)
        return JSONResponse(payload, status_code=error.status)

    @app.exception_handler(ProtocolError)
    async def protocol_error(request, error):
        return JSONResponse({'error': 'invalid_request'}, status_code=422)

    @app.exception_handler(psycopg.Error)
    async def database_error(request, error):
        return JSONResponse({'error': 'storage_unavailable'}, status_code=503)

    @app.get('/api/v1/session')
    def session(token=Depends(device_token)):
        return store.session(token)

    @app.post('/api/v1/events')
    async def ingest(request: Request, token=Depends(device_token)):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BODY:
                return JSONResponse({'error': 'request_too_large'}, status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise ProtocolError('Invalid JSON') from None
        return await run_in_threadpool(store.ingest, token, body)

    @app.get('/api/v1/messages/{event_id}')
    def message(event_id: str, token=Depends(device_token)):
        return jsonable_encoder(store.message(event_id, token))

    @app.put('/api/v1/events/{event_id}/media/{part_index}')
    async def upload_media(event_id: str, part_index: int, request: Request, token=Depends(device_token)):
        limit = get_max_media_bytes()
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > limit:
                return JSONResponse({'error': 'media_too_large'}, status_code=413)
        return jsonable_encoder(await run_in_threadpool(
            media_svc.upload_attachment,
            token,
            event_id,
            part_index,
            bytes(raw),
            request.headers.get('x-w2f-sha256'),
            request.headers.get('x-w2f-device-id'),
            request.headers.get('x-w2f-auth-version'),
        ))

    @app.get('/api/v1/media/{media_id}')
    def get_device_media(media_id: str, token=Depends(device_token)):
        return jsonable_encoder(media_svc.get_device_media(token, media_id))

    @app.get('/api/v1/media/{media_id}/content')
    def get_device_media_content(media_id: str, token=Depends(device_token)):
        data, content_type, filename = media_svc.get_device_media_content(token, media_id)
        return Response(
            content=data,
            media_type=content_type,
            headers={'Content-Disposition': content_disposition_attachment(filename)},
        )

    def authenticate(credentials: HTTPBasicCredentials = Depends(basic)) -> None:
        user_ok = secrets.compare_digest(credentials.username.encode(), settings.admin_user.encode())
        password_ok = secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
        if not (user_ok and password_ok):
            raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Basic"})

    @app.middleware("http")
    async def response_headers(request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin" if request.url.path.startswith("/admin/") else "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
        })
        return response

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        try:
            check_dependencies(settings)
        except (StoreError, psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            return JSONResponse({"status": "unavailable", "error": "incompatible_database"}, status_code=503)
        except (psycopg.Error, OSError):
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @app.get("/api/status", dependencies=[Depends(authenticate)])
    def status():
        check = ready()
        if isinstance(check, JSONResponse):
            return check
        return {"status": "ok", "environment": settings.environment, "release": settings.release}

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(authenticate)])
    def dashboard():
        check = ready()
        healthy = not isinstance(check, JSONResponse)
        status_text = "服务已就绪" if healthy else "服务暂未就绪，请稍后重试"
        return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>W2F 云端管理</title>
<style>body{{font:16px/1.7 system-ui;background:#f4f6f8;color:#17252e;margin:0}}
main{{max-width:760px;margin:10vh auto;padding:32px}}section{{background:white;border-radius:16px;padding:28px;margin:24px 0}}
small{{color:#536571}}h1{{margin:0}}.badge{{color:#216449}}</style><main>
<small>W2F · v0.4.0 云端原型</small><nav><a href="/admin/overview">运行总览与诊断</a> · <a href="/admin/users">试用者与设备</a> · <a href="/admin/apps">飞书应用</a> · <a href="/admin/contacts">人员与联系人</a> · <a href="/admin/chats">建群与绑定</a></nav><h1>云端管理</h1><section>
<h2 class="badge">{status_text}</h2><p>环境：{html.escape(settings.environment)}</p>
<p>版本：{html.escape(settings.release[:12])}</p></section><section>
<h2>文本采集接入已开放</h2><p>设备可上传文本并查询云端保存状态。用户与设备可通过后台接入；管理员可配置飞书应用并检查认证与权限。群绑定和飞书文本投递通过受限管理命令配置，默认暂停投递。</p>
</section></main></html>""", status_code=200 if healthy else 503)

    from cloud.admin import install
    install(app, store, authenticate)
    from cloud.admin_ui import install as install_ui
    install_ui(app, store, authenticate)
    from cloud.admin_apps_ui import install as install_apps_ui
    install_apps_ui(app, store, authenticate)
    from cloud.admin_contacts_ui import install as install_contacts_ui
    install_contacts_ui(app, store, authenticate)
    from cloud.admin_chats_ui import install as install_chats_ui
    install_chats_ui(app, store, authenticate)
    from cloud.admin_overview_ui import install as install_overview_ui
    install_overview_ui(app, store, authenticate)
    return app
