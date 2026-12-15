"""Offline, single-owner configuration import for disposable Slice F snapshots."""
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import uuid

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from client.pairing import reference
from cloud.applications import Applications, valid_credentials
from cloud.store import LEGACY_READY, TENANT_READY, LOCK, Store, StoreError
from cloud.tenant_access import TenantAccessStore, digest, password_hash
from cloud.tenant_keys import Keyring


def require(ok, code="snapshot_conflict"):
    if not ok:
        raise StoreError(code, 409)


def validate(host, port):
    # Match the fixture namespace lexically before even stat'ing a path.
    if (not re.fullmatch(r"(?:/private)?/tmp/w2f-pg-[a-z0-9_]{8}(?:/\.)?", host)
            or type(port) is not int or not 20000 <= port < 60000
            or any(k.startswith("PG") for k in os.environ)):
        raise ValueError("isolated_socket_required")
    root = Path(host)
    socket = root / f".s.PGSQL.{port}"
    if (root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077
            or socket.is_symlink() or not socket.is_socket() or socket.stat().st_uid != os.getuid()):
        raise ValueError("private_cluster_required")
    return root


def connect(settings, name="w2f", *, readonly=False, autocommit=False):
    root = validate(settings.database_host, settings.database_port)
    require(name in {"postgres", "w2f", "witness", "s0"} and settings.environment in {"v040-ci", "v050-ci"})
    require(settings.data_dir == root and re.fullmatch(r"http://127\.0\.0\.1:[0-9]{4,5}", settings.feishu_base_url),
            "isolated_fixture_required")
    db = psycopg.connect(host=str(root), port=settings.database_port, user="w2f", dbname=name,
                         password=settings.database_password, connect_timeout=3, row_factory=dict_row,
                         autocommit=autocommit, options="-c search_path=public -c lock_timeout=5000")
    try:
        if readonly:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        require(Path(db.execute("SHOW data_directory").fetchone()["data_directory"]).resolve()
                == (root / "data").resolve())
        return db
    except BaseException:
        db.close()
        raise


def identity(db):
    return db.execute("""SELECT system_identifier,oid FROM pg_control_system(),pg_database
                         WHERE datname=current_database()""").fetchone()


def inventory(db):
    """Stable counts and SHA-256 per table. No archived value leaves this function."""
    result = {}
    for row in db.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'"):
        name = row["tablename"]
        query = sql.SQL("SELECT to_jsonb(t)::text AS line FROM {} t ORDER BY 1").format(sql.Identifier(name))
        sha, count = hashlib.sha256(), 0
        for item in db.execute(query):
            sha.update(item["line"].encode() + b"\n")
            count += 1
        result[name] = (count, sha.digest())
    return result


def device_material():
    return dict(local_key=secrets.token_hex(32), token=secrets.token_urlsafe(32), pairing_id=str(uuid.uuid4()))


def upgrade(source, target, login, password, material):
    """No implicit pairing or credential reuse. Caller supplies fresh per-device material."""
    validate(source.database_host, source.database_port)
    root = validate(target.database_host, target.database_port)
    require(source.environment == "v040-ci" and target.environment == "v050-ci")
    require((source.database_host, source.database_port) != (target.database_host, target.database_port),
            "same_database")
    with connect(source, readonly=True) as old, connect(target) as new:
        require(identity(old) != identity(new), "same_database")
        require(old.execute(LEGACY_READY).fetchone())
        require(not new.execute("SELECT to_regclass('public.w2f_schema') AS t").fetchone()["t"])
        path = target.master_key_file
        require(path is not None and path.parent == root and not path.is_symlink() and path.is_file()
                and path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o077, "master_key_unavailable")
        ring = Keyring(target, excluded=(source.admin_password, source.database_password))
        require(16 <= len(password) <= 256 and re.fullmatch("[a-z0-9_.-]{3,64}", login) and password not in
                (source.database_password, source.admin_password, target.database_password, target.admin_password))
        users = old.execute("SELECT * FROM w2f_users").fetchall()
        require(len(users) == 1 and users[0]["enabled"], "single_active_owner_required")
        owner = users[0]["id"]
        apps = old.execute("SELECT * FROM w2f_applications WHERE NOT removed ORDER BY id").fetchall()
        devices = old.execute("SELECT * FROM w2f_devices ORDER BY id").fetchall()
        bindings = old.execute("SELECT * FROM w2f_bindings ORDER BY id").fetchall()
        require(1 <= len(apps) <= 10 and set(material) == {d["id"] for d in devices})
        require(not old.execute("""SELECT 1 FROM w2f_messages m LEFT JOIN w2f_delivery_jobs j USING(event_id)
            WHERE j.state IS DISTINCT FROM 'sent' OR NOT EXISTS
            (SELECT 1 FROM w2f_delivery_parts p WHERE p.event_id=m.event_id)
            OR EXISTS (SELECT 1 FROM w2f_delivery_parts p WHERE p.event_id=m.event_id
                       AND (state<>'sent' OR message_id IS NULL)) LIMIT 1""").fetchone(),
                "undrained_legacy_queue")
        cipher = Applications(Store(source)).cipher
        # Authenticate all legacy inputs even on retry. No plaintext in SQL.
        try:
            credentials = {}
            for app in apps:
                secret = cipher.decrypt(app["secret_cipher"].encode()).decode()
                valid_credentials(app["app_id"], secret)
                credentials[app["id"]] = (app["app_id"], secret)
        except Exception:
            raise StoreError("credential_unavailable", 503) from None

        new.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        if not new.execute("SELECT to_regclass('public.access_schema') AS t").fetchone()["t"]:
            require(not new.execute("SELECT 1 FROM pg_tables WHERE schemaname='public'").fetchone())
            TenantAccessStore.migrate_in(new)
        else:
            require(new.execute(TENANT_READY).fetchone())
        prior = new.execute("SELECT * FROM access_tenants").fetchall()
        if prior:
            require(len(prior) == 1 and prior[0]["id"] == owner and prior[0]["login_hash"] == digest(login)
                    and hmac.compare_digest(prior[0]["password_hash"], password_hash(password, prior[0]["salt"])))
        else:
            salt, invitation = secrets.token_bytes(16), uuid.uuid4()
            new.execute("""INSERT INTO access_invitations(id,code_hash,expires_at,consumed_at)
                         VALUES(%s,%s,now(),now())""", (invitation, secrets.token_bytes(32)))
            new.execute("""INSERT INTO access_tenants(id,invitation_id,login_hash,salt,password_hash,app_limit)
                         VALUES(%s,%s,%s,%s,%s,%s)""",
                        (owner, invitation, digest(login), salt, password_hash(password, salt), len(apps)))

        def insert_or_verify(table, fields, extra=None):
            if prior:
                stored = new.execute(f"SELECT * FROM {table} WHERE id=%s", (fields["id"],)).fetchone()
                require(stored and all(stored[k] == v for k, v in fields.items()))
                return stored
            values = fields | (extra or {})
            columns = ",".join(values)
            marks = ",".join(["%s"] * len(values))
            return new.execute(f"INSERT INTO {table}({columns}) VALUES({marks}) RETURNING *",
                               tuple(values.values())).fetchone()

        by_app = {a["app_id"]: a for a in apps}
        for app in apps:
            name = app["app_id"]
            fields = dict(id=app["id"], tenant_id=owner, app_hash=digest(name), enabled=app["enabled"],
                          revision=app["revision"], masked_app_id="cli_****" + (name[-4:] if len(name) > 8 else ""))
            pair = credentials[app["id"]]
            row = insert_or_verify("access_apps", fields, None if prior else dict(secret_cipher=ring.seal(fields, pair)))
            require(tuple(ring.open(row)) == pair)
        for device in devices:
            item = device["id"]
            key = material[item]
            require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", key["token"])
                    and digest(key["token"]).hex() != device["token_hash"]
                    and re.fullmatch("[a-f0-9]{64}", key["local_key"]))
            selected = [b for b in bindings if b["device_id"] == item]
            refs = [reference(key, "group", b["talker"]) for b in selected if b["enabled"] and device["enabled"]]
            require(len(refs) <= 10)
            pairing = uuid.UUID(key["pairing_id"])
            if not prior:
                new.execute("INSERT INTO access_pairings(id,tenant_id,consumed) VALUES(%s,%s,true)", (pairing, owner))
            expires = new.execute("SELECT now()+interval '30 days' AS expiry").fetchone()["expiry"]
            insert_or_verify("access_devices", dict(id=item, tenant_id=owner, pairing_id=pairing,
                             token_hash=digest(key["token"]), enabled=device["enabled"], sources=refs,
                             account_ref=reference(key, "account", device["source_account"])), dict(expires_at=expires))
            for b in selected:
                app = by_app.get(b["target_app_id"])
                chat = b["target_chat_id"]
                require(app and chat and re.fullmatch("oc_[a-zA-Z0-9_]{1,128}", chat), "unmapped_target")
                if not prior:
                    new.execute("INSERT INTO access_targets VALUES(%s,%s) ON CONFLICT DO NOTHING", (chat, owner))
                enabled = b["enabled"] and device["enabled"] and app["enabled"]
                deadline = new.execute("SELECT now()+make_interval(mins=>%s) AS expiry",
                                       (target.binding_minutes if enabled else 0,)).fetchone()["expiry"]
                insert_or_verify("access_bindings", dict(id=b["id"], tenant_id=owner, device_id=item,
                    application_id=app["id"], source_ref=reference(key, "group", b["talker"]), chat_id=chat,
                    enabled=enabled, paused=not b["delivery_enabled"]), dict(expires_at=deadline))
        for table, rows in (("access_apps", apps), ("access_devices", devices), ("access_bindings", bindings)):
            require(new.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == len(rows))
        return int(not prior)
