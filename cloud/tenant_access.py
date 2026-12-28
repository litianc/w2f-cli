"""Single-user tenants. Authentication and each owned operation share one transaction."""
from contextlib import contextmanager
import hashlib
import secrets
import threading
import uuid

from cloud.store import Database, StoreError
from cloud.tenant_keys import Keyring

SCHEMA = """
CREATE TABLE access_schema(version integer PRIMARY KEY);
INSERT INTO access_schema VALUES(1);
CREATE TABLE access_invitations(
    id uuid PRIMARY KEY, code_hash bytea UNIQUE NOT NULL, expires_at timestamptz NOT NULL,
    revoked boolean NOT NULL DEFAULT false, consumed_at timestamptz);
CREATE TABLE access_tenants(
    id uuid PRIMARY KEY, invitation_id uuid UNIQUE NOT NULL REFERENCES access_invitations(id),
    login_hash bytea UNIQUE NOT NULL, salt bytea NOT NULL, password_hash bytea NOT NULL,
    app_limit integer NOT NULL DEFAULT 1 CHECK(app_limit BETWEEN 1 AND 10));
CREATE TABLE access_sessions(
    token_hash bytea PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    expires_at timestamptz NOT NULL);
CREATE INDEX access_session_owner ON access_sessions(tenant_id);
CREATE TABLE access_apps(
    id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    app_hash bytea NOT NULL UNIQUE, masked_app_id text NOT NULL, secret_cipher text NOT NULL,
    enabled boolean NOT NULL DEFAULT true, revision bigint NOT NULL DEFAULT 1,
    UNIQUE(tenant_id,id));
CREATE TABLE access_devices(
    id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    enabled boolean NOT NULL DEFAULT true, UNIQUE(tenant_id,id));
CREATE TABLE access_bindings(
    id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES access_tenants(id),
    device_id uuid NOT NULL, application_id uuid NOT NULL, enabled boolean NOT NULL DEFAULT false,
    FOREIGN KEY(tenant_id,device_id) REFERENCES access_devices(tenant_id,id),
    FOREIGN KEY(tenant_id,application_id) REFERENCES access_apps(tenant_id,id));
"""
# Fixed projections only. Neither user input nor credential columns enter these queries.
PROJECTIONS = {
    "apps": "SELECT id,enabled,revision,masked_app_id FROM access_apps",
    "devices": """SELECT id,enabled,expires_at,last_seen_at,
        enabled AND last_seen_at IS NOT NULL AND last_seen_at>clock_timestamp()-interval '2 minutes' AS online FROM access_devices""",
    "bindings": """SELECT id,id AS binding_id,id AS stream_id,device_id,application_id,source_ref,chat_id,enabled,paused,expires_at
                   FROM access_bindings""",
}
PASSWORD_SLOTS = threading.BoundedSemaphore(4)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def password_hash(password, salt):
    # Bound concurrent memory use even on anonymous login attempts.
    with PASSWORD_SLOTS:
        return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)


def required(row):
    if not row:
        raise StoreError("not_found", 404)
    return row


class TenantAccessStore(Database):
    def __init__(self, settings):
        if not settings.tenant_mode:
            raise StoreError("tenant_mode_required", 503)
        super().__init__(settings)
        Keyring(settings)

    def migrate(self):
        with self.connection(write=True) as db:
            self.migrate_in(db)

    @staticmethod
    def migrate_in(db):
        """Allow an offline import to commit schema and configuration atomically."""
        if db.execute("SELECT to_regclass('public.w2f_schema') AS name").fetchone()["name"]:
            raise StoreError("incompatible_database", 503)
        if not db.execute("SELECT to_regclass('public.access_schema') AS name").fetchone()["name"]:
            db.execute(SCHEMA)
        versions = db.execute("SELECT version FROM access_schema").fetchall()
        if versions == [{"version": 1}]:
            from cloud.tenant_pairing import MIGRATION
            db.execute(MIGRATION)
            versions = [{"version": 2}]
        if versions == [{"version": 2}]:
            from cloud.tenant_relay import MIGRATION
            db.execute(MIGRATION)
            versions = [{"version": 3}]
        if versions == [{"version": 3}]:
            from cloud.tenant_schedule import MIGRATION
            db.execute(MIGRATION)
            versions = [{"version": 4}]
        if versions == [{"version": 4}]:
            from cloud.tenant_media import MIGRATION
            db.execute(MIGRATION)
        elif versions != [{"version": 5}]:
            raise StoreError("access_schema_version", 503)
        # Independent additive console fields on the D schema.
        db.execute("ALTER TABLE access_devices ADD COLUMN IF NOT EXISTS last_seen_at timestamptz")
        db.execute("ALTER TABLE access_bindings ADD COLUMN IF NOT EXISTS paused boolean NOT NULL DEFAULT false")

    def rewrap(self):
        ring = Keyring(self.settings)
        with self.connection(write=True) as db:
            db.execute("LOCK TABLE access_apps IN EXCLUSIVE MODE")
            for row in db.execute("SELECT * FROM access_apps").fetchall():
                new = ring.seal(row, ring.open(row))
                db.execute("UPDATE access_apps SET secret_cipher=%s WHERE id=%s", (new, row["id"]))

    def invite(self, minutes):
        code = secrets.token_urlsafe(32)
        with self.connection() as db:
            row = db.execute("""INSERT INTO access_invitations(id,code_hash,expires_at)
                VALUES(%s,%s,clock_timestamp()+make_interval(mins=>%s)) RETURNING id,expires_at""",
                (uuid.uuid4(), digest(code), minutes)).fetchone()
            return dict(row, code=code)

    def invitations(self):
        with self.connection() as db:
            return db.execute("""SELECT id,expires_at,revoked,consumed_at IS NOT NULL AS redeemed
                FROM access_invitations ORDER BY expires_at DESC""").fetchall()

    def revoke_invitation(self, invitation):
        with self.connection() as db:
            return required(db.execute("""UPDATE access_invitations SET revoked=true
                WHERE id=%s AND consumed_at IS NULL RETURNING id,revoked""", (invitation,)).fetchone())

    def quotas(self):
        with self.connection() as db:
            return db.execute("""SELECT id AS tenant_id,app_limit,EXISTS (
                SELECT 1 FROM access_cooldowns c WHERE c.tenant_id=t.id AND scope='admin'
                AND resume_at>clock_timestamp()) AS limited FROM access_tenants t ORDER BY id""").fetchall()

    def set_limit(self, tenant, limited):
        with self.connection() as db:
            required(db.execute("SELECT id FROM access_tenants WHERE id=%s FOR UPDATE", (tenant,)).fetchone())
            if limited:
                db.execute("""INSERT INTO access_cooldowns VALUES (%s,'admin',clock_timestamp()+interval '10 minutes')
                    ON CONFLICT (tenant_id,scope) DO UPDATE SET resume_at=excluded.resume_at""", (tenant,))
            else:
                db.execute("DELETE FROM access_cooldowns WHERE tenant_id=%s AND scope='admin'", (tenant,))
            return dict(limited=limited)

    def set_quota(self, tenant, limit):
        with self.connection() as db:
            return required(db.execute("""UPDATE access_tenants SET app_limit=%s WHERE id=%s
                RETURNING id AS tenant_id,app_limit""", (limit, tenant)).fetchone())

    def health(self):
        Keyring(self.settings)
        with self.connection() as db:
            # E alone also used version 5. Refuse readiness until the console
            # columns and media table are present together.
            db.execute("""SELECT d.last_seen_at,b.paused,m.media_slot
                FROM access_devices d,access_bindings b,access_relay_media m LIMIT 0""")
            row = db.execute("""SELECT (SELECT count(*) FROM access_tenants) AS tenants,
                (SELECT count(*) FROM access_sessions WHERE expires_at>clock_timestamp()) AS sessions
                FROM access_schema WHERE version=5""").fetchone()
            if not row:
                raise StoreError("access_schema_version", 503)
            return row

    @staticmethod
    def _issue(db, tenant):
        token = secrets.token_urlsafe(32)
        row = db.execute("""INSERT INTO access_sessions(token_hash,tenant_id,expires_at)
            VALUES(%s,%s,clock_timestamp()+interval '12 hours') RETURNING tenant_id,expires_at""",
            (digest(token), tenant)).fetchone()
        return dict(row, token=token)

    def redeem(self, code, login, password):
        tenant, salt = uuid.uuid4(), secrets.token_bytes(16)
        with self.connection() as db:
            invitation = db.execute("""UPDATE access_invitations SET consumed_at=clock_timestamp()
                WHERE code_hash=%s AND NOT revoked AND consumed_at IS NULL AND expires_at>clock_timestamp()
                RETURNING id""", (digest(code),)).fetchone()
            if not invitation:
                raise StoreError("invalid_invitation", 403)
            created = db.execute("""INSERT INTO access_tenants(id,invitation_id,login_hash,salt,password_hash)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                (tenant, invitation["id"], digest(login), salt, password_hash(password, salt))).fetchone()
            if not created:
                raise StoreError("login_unavailable", 409)
            return self._issue(db, tenant)

    def login(self, login, password):
        with self.connection() as db:
            row = db.execute("SELECT id,salt,password_hash FROM access_tenants WHERE login_hash=%s",
                             (digest(login),)).fetchone()
        candidate = password_hash(password, row["salt"] if row else bytes(16))
        if not row or not secrets.compare_digest(candidate, row["password_hash"]):
            raise StoreError("unauthorized", 401)
        with self.connection() as db:
            if not db.execute("SELECT id FROM access_tenants WHERE id=%s FOR UPDATE", (row["id"],)).fetchone():
                raise StoreError("unauthorized", 401)
            db.execute("DELETE FROM access_sessions WHERE tenant_id=%s AND expires_at<=clock_timestamp()", (row["id"],))
            return self._issue(db, row["id"])

    @contextmanager
    def authenticated(self, token):
        token_hash = digest(token)
        with self.connection() as db:
            # Serialize per tenant, including revocation, quota changes and external probes.
            tenant = db.execute("""SELECT t.id,t.app_limit FROM access_tenants t
                JOIN access_sessions s ON t.id=s.tenant_id WHERE s.token_hash=%s FOR UPDATE OF t""",
                (token_hash,)).fetchone()
            # A concurrent logout may have committed while we waited for the tenant lock.
            if not tenant or not db.execute("""SELECT 1 FROM access_sessions
                WHERE token_hash=%s AND tenant_id=%s AND expires_at>clock_timestamp()""",
                (token_hash, tenant["id"])).fetchone():
                raise StoreError("unauthorized", 401)
            from cloud.tenant_pairing import expire
            expire(db, tenant["id"])
            yield Tenant(db, self.settings, tenant["id"], tenant["app_limit"], token_hash)


class Tenant:
    """Only created after authentication. No operation accepts an owner argument."""

    def __init__(self, db, settings, tenant_id, app_limit, token_hash):
        self.db, self.settings = db, settings
        self.id, self.app_limit, self.token_hash = tenant_id, app_limit, token_hash

    def logout(self, all_sessions=False):
        if all_sessions:
            self.db.execute("DELETE FROM access_sessions WHERE tenant_id=%s", (self.id,))
        else:
            self.db.execute("DELETE FROM access_sessions WHERE tenant_id=%s AND token_hash=%s",
                            (self.id, self.token_hash))
        return {"revoked": True}

    def resources(self, kind, item=None):
        query = PROJECTIONS[kind] + " WHERE tenant_id=%s"
        if item is not None:
            return required(self.db.execute(query + " AND id=%s", (self.id, item)).fetchone())
        return self.db.execute(query + " ORDER BY id", (self.id,)).fetchall()

    def diagnostics(self):
        return self.db.execute("""SELECT
            (SELECT count(*) FROM access_devices WHERE tenant_id=%s) AS devices,
            (SELECT count(*) FROM access_bindings WHERE tenant_id=%s) AS bindings,
            (SELECT count(*) FROM access_apps WHERE tenant_id=%s) AS apps""", (self.id,) * 3).fetchone()

    def register(self, app_id, secret):
        count = self.db.execute("SELECT count(*) AS n FROM access_apps WHERE tenant_id=%s", (self.id,)).fetchone()
        if count["n"] >= self.app_limit:
            raise StoreError("quota_exceeded", 409)
        row = dict(id=uuid.uuid4(), tenant_id=self.id, app_hash=digest(app_id))
        masked = "cli_****" + (app_id[-4:] if len(app_id) > 8 else "")
        cipher = Keyring(self.settings).seal(row, (app_id, secret))
        if not self.db.execute("""INSERT INTO access_apps(id,tenant_id,app_hash,masked_app_id,secret_cipher)
            VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (row["id"], self.id, row["app_hash"], masked, cipher)).fetchone():
            raise StoreError("application_unavailable", 409)
        return self.resources("apps", row["id"])

    def _app(self, item):
        return required(self.db.execute("SELECT * FROM access_apps WHERE tenant_id=%s AND id=%s",
                                        (self.id, item)).fetchone())

    def change(self, item, revision, *, secret=None, enabled=None):
        row = self._app(item)
        if row["revision"] != revision:
            raise StoreError("application_changed", 409)
        if secret is not None:
            ring = Keyring(self.settings)
            app_id, _ = ring.open(row)
            cipher = ring.seal(row, (app_id, secret))
            self.db.execute("""UPDATE access_apps SET secret_cipher=%s,revision=revision+1
                WHERE tenant_id=%s AND id=%s""", (cipher, self.id, item))
        else:
            self.db.execute("""UPDATE access_apps SET enabled=%s,revision=revision+1
                WHERE tenant_id=%s AND id=%s""", (enabled, self.id, item))
        # A changed credential or state needs explicit target confirmation again.
        self.db.execute("""UPDATE access_bindings SET enabled=false,expires_at=least(expires_at,clock_timestamp())
                        WHERE tenant_id=%s AND application_id=%s""",
                        (self.id, item))
        return self.resources("apps", item)

    def preflight(self, item, email, confirm_side_effects):
        from cloud.tenant_preflight import preflight
        row = self._app(item)
        if not row["enabled"]:
            raise StoreError("application_disabled", 409)
        app_id, secret = Keyring(self.settings).open(row)
        return preflight(self.settings, str(self.id), app_id, secret, email, confirm_side_effects)


if __name__ == "__main__":
    import argparse
    import psycopg
    from cloud.app import Settings

    parser = argparse.ArgumentParser(description="Re-encrypt tenant credentials during offline maintenance.")
    parser.add_argument("command", choices=["rewrap"])
    parser.parse_args()
    try:
        TenantAccessStore(Settings.from_env()).rewrap()
    except (StoreError, psycopg.Error, ValueError, KeyError, OSError):
        raise SystemExit("Rewrap failed. Check mode, schema and key versions.") from None
    print("rewrapped")
