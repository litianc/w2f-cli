"""Apply additive schema migrations before exposing the HTTP listener."""
import uvicorn
from cloud.app import Settings
from cloud.store import Store

if __name__ == '__main__':
    settings = Settings.from_env()
    if settings.tenant_mode:
        from cloud.tenant_access import TenantAccessStore
        TenantAccessStore(settings).migrate()
    else:
        Store(settings).migrate()
    uvicorn.run('cloud.app:create_app', factory=True, host='0.0.0.0', port=8080,
                access_log=False, proxy_headers=False)
