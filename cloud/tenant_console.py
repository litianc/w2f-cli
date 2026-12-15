"""Owner-only console projections and lifecycle operations, inside the authenticated transaction."""
import secrets

from cloud import tenant_media, tenant_pairing as pairing
from cloud.feishu import DeliveryError
from cloud.store import StoreError
from cloud.tenant_access import password_hash, required


def delivery(tenant):
    # One row per binding, content type and state. Never expose event or message identifiers.
    rows = tenant.db.execute("""SELECT binding_id,'text' AS kind,state,count(*) AS count,
        max(created_at) AS last_received_at FROM access_relay
        WHERE tenant_id=%s AND created_at>clock_timestamp()-interval '24 hours'
        GROUP BY binding_id,state ORDER BY binding_id,state""", (tenant.id,)).fetchall()
    for item in tenant_media.summary(tenant):
        rows.append(dict(kind="media", **{k: item[k] for k in (
            "binding_id", "delivered", "pending", "unknown", "failed", "error_code", "error_codes")}))
    return rows


def erase(tenant, password):
    db, owner = tenant.db, (tenant.id,)
    row = db.execute("SELECT salt,password_hash FROM access_tenants WHERE id=%s", owner).fetchone()
    if not secrets.compare_digest(row["password_hash"], password_hash(password, row["salt"])):
        raise StoreError("confirmation_failed", 403)
    # Fence actual sends (FOR SHARE) and new receipt inserts (FK key locks)
    # before deleting children. Older HTTP probes must reauthorize after returning.
    db.execute("SELECT id FROM access_bindings WHERE tenant_id=%s FOR UPDATE", owner).fetchall()
    media = tenant_media.purge(tenant)
    fragments = db.execute("DELETE FROM access_relay WHERE tenant_id=%s", owner).rowcount
    bindings = db.execute("DELETE FROM access_bindings WHERE tenant_id=%s", owner).rowcount
    devices = db.execute("DELETE FROM access_devices WHERE tenant_id=%s", owner).rowcount
    apps = db.execute("DELETE FROM access_apps WHERE tenant_id=%s", owner).rowcount
    for table in ("targets", "pairings", "sessions", "budgets", "cooldowns"):
        db.execute(f"DELETE FROM access_{table} WHERE tenant_id=%s", owner)
    invitation = db.execute("DELETE FROM access_tenants WHERE id=%s RETURNING invitation_id", owner).fetchone()
    db.execute("DELETE FROM access_invitations WHERE id=%s", (invitation["invitation_id"],))
    return dict(erased=True, devices=devices, apps=apps, bindings=bindings, fragments=fragments, media=media)


def remove_app(tenant, app):
    tenant._app(app)
    scope = (tenant.id, app)
    tenant.db.execute("""SELECT id FROM access_bindings
        WHERE tenant_id=%s AND application_id=%s FOR UPDATE""", scope).fetchall()
    tenant_media.purge(tenant, application=app)
    tenant.db.execute("""DELETE FROM access_relay r USING access_bindings b
        WHERE r.tenant_id=b.tenant_id AND r.binding_id=b.id AND b.tenant_id=%s AND b.application_id=%s""", scope)
    tenant.db.execute("DELETE FROM access_bindings WHERE tenant_id=%s AND application_id=%s", scope)
    tenant.db.execute("DELETE FROM access_apps WHERE tenant_id=%s AND id=%s", scope)
    return dict(deleted=True)


def set_state(tenant, item, *, paused=False, renew=False):
    binding = tenant.resources("bindings", item)
    if not binding["enabled"] or (renew and binding["paused"]):
        raise StoreError("binding_inactive", 409)
    if not paused:
        row = tenant._app(binding["application_id"])
        if (not row["enabled"] or binding["source_ref"] not in pairing.sources(tenant, binding["device_id"])
                or not pairing.verify_target(tenant.settings, row, binding["chat_id"])):
            raise StoreError("target_unconfirmed", 409)
    if renew:
        deadline = pairing.binding_deadline(tenant, binding["device_id"])
        # A shorter policy applies to new grants. Retain any longer unexpired
        # grant, but never exceed the device's own deadline.
        return required(tenant.db.execute("""UPDATE access_bindings b
            SET expires_at=least(greatest(b.expires_at,%s),d.expires_at)
            FROM access_devices d WHERE d.id=b.device_id AND d.tenant_id=b.tenant_id
            AND b.tenant_id=%s AND b.id=%s AND b.enabled AND NOT b.paused AND d.enabled
            AND b.expires_at>clock_timestamp() AND d.expires_at>clock_timestamp()
            RETURNING b.id,b.expires_at""", (deadline, tenant.id, item)).fetchone())
    return required(tenant.db.execute("""UPDATE access_bindings SET paused=%s
        WHERE tenant_id=%s AND id=%s AND enabled AND expires_at>clock_timestamp() RETURNING id,paused""",
        (paused, tenant.id, item)).fetchone())


def create_target(tenant, body):
    if body.source_ref not in pairing.sources(tenant, body.device_id):
        raise StoreError("not_found", 404)
    app = tenant._app(body.application_id)
    if not app["enabled"] or app["revision"] != body.revision:
        raise StoreError("application_changed", 409)
    if tenant.db.execute("""SELECT 1 FROM access_bindings
        WHERE tenant_id=%s AND device_id=%s AND source_ref=%s AND enabled""",
        (tenant.id, body.device_id, body.source_ref)).fetchone():
        raise StoreError("binding_conflict", 409)
    try:
        transport, token = pairing.transport_for(tenant.settings, app)
        users = transport.directory_search(token, email=body.email)["candidates"]
        if len(users) != 1:
            raise StoreError("member_unconfirmed", 409)
        chat = transport.create_chat(token, "W2F 镜像", member_open_ids=[users[0]["open_id"]])
    except DeliveryError:
        raise StoreError("creation_unconfirmed", 409) from None
    return pairing.bind(tenant, body.device_id, body.source_ref, body.application_id, body.revision, chat["chat_id"])
