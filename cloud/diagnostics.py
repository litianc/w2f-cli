"""Read-only operations overview and sanitized diagnostics bundle service."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import uuid

import psycopg

from cloud.applications import Applications
from cloud.chats import Chats
from cloud.contacts import Contacts
from cloud.delivery import Delivery
from cloud.enrollment import Enrollment, user_row
from cloud.store import StoreError
from w2f_protocol.ingest import encode, identifier

BUNDLE_VERSION = 'w2f-diagnostics-v1'
DEFAULT_OFFLINE_THRESHOLD_SECONDS = 300
REDACTED = '[REDACTED]'
REDACT_KEY_RE = re.compile(r'(secret|token|password|cookie|authorization|content|text|body)', re.IGNORECASE)

_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}')
_BASIC_RE = re.compile(r'(?i)\bBasic\s+[A-Za-z0-9+/=]{6,}')
_KV_CREDENTIAL_RE = re.compile(
    r'(?i)\b(app_secret|secret_cipher|access_token|tenant_access_token|refresh_token|password|secret|token|cookie|authorization)\b(\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,;]+)'
)
_FERNET_RE = re.compile(r'\bgAAAAA[A-Za-z0-9_-]{20,}=*')
_MOCK_TOKEN_RE = re.compile(r'\bmock-token-[A-Za-z0-9_.-]+')
_SYNTHETIC_SECRET_RE = re.compile(r'\bsynthetic-[A-Za-z0-9_-]{8,}')
_RAW_APP_ID_RE = re.compile(r'\bcli_[A-Za-z0-9_]{3,128}\b')


def mask_app_id(app_id: str | None) -> str | None:
    """Mask a Feishu app_id so diagnostics never expose full raw credentials/IDs."""
    if not app_id or not isinstance(app_id, str):
        return None
    cleaned = app_id.strip()
    if not cleaned:
        return None
    if cleaned.startswith('cli_'):
        rest = cleaned[4:]
        if len(rest) <= 4:
            return 'cli_' + ('*' * max(4, len(rest)))
        if len(rest) <= 8:
            return f'cli_{rest[:2]}****{rest[-2:]}'
        return f'cli_{rest[:3]}****{rest[-3:]}'
    if len(cleaned) <= 6:
        return '*' * len(cleaned)
    return f'{cleaned[:2]}****{cleaned[-2:]}'


def _scrub_string(value: str) -> str:
    text = _BEARER_RE.sub('Bearer ' + REDACTED, value)
    text = _BASIC_RE.sub('Basic ' + REDACTED, text)
    text = _KV_CREDENTIAL_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}{REDACTED}', text)
    text = _FERNET_RE.sub(REDACTED, text)
    text = _MOCK_TOKEN_RE.sub(REDACTED, text)
    text = _SYNTHETIC_SECRET_RE.sub(REDACTED, text)
    text = _RAW_APP_ID_RE.sub(lambda m: mask_app_id(m.group(0)) or REDACTED, text)
    return text


def sanitize_diagnostics_value(value):
    """Recursively redact secrets, tokens, passwords, cookies, and chat bodies."""
    if isinstance(value, dict):
        sanitized = {}
        for k, v in value.items():
            key_str = str(k)
            if REDACT_KEY_RE.search(key_str):
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = sanitize_diagnostics_value(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [sanitize_diagnostics_value(item) for item in value]
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Path):
        return value.name
    if isinstance(value, str):
        return _scrub_string(value)
    return value


def _parse_timestamp(value) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned.endswith('Z'):
            cleaned = cleaned[:-1] + '+00:00'
        try:
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            try:
                return float(cleaned)
            except ValueError:
                return None
    return None


def _format_timestamp(value) -> str | None:
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    epoch = _parse_timestamp(value)
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _max_iso_timestamp(values) -> str | None:
    best_epoch = None
    best_iso = None
    for item in values:
        epoch = _parse_timestamp(item)
        if epoch is not None and (best_epoch is None or epoch > best_epoch):
            best_epoch = epoch
            best_iso = _format_timestamp(epoch)
    return best_iso


def collect_storage_summary(
    path: Path,
    observed_at: str,
    *,
    low_space_bytes: int = 512 * 1024 * 1024,
    low_space_percent: float = 90.0,
    max_walk_entries: int = 5000,
) -> dict:
    """Collect read-only filesystem capacity and bounded data-directory usage."""
    target = Path(path)
    label = target.name or 'data_dir'
    try:
        if not target.exists() or not target.is_dir():
            return dict(
                observed_at=observed_at,
                available=False,
                writable=False,
                status='unavailable',
                error='storage_unavailable',
                path_label=label,
            )
        usage = shutil.disk_usage(target)
        writable = os.access(target, os.W_OK)
        data_bytes = 0
        entries = 0
        truncated = False
        stack = [target]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        entries += 1
                        if entries > max_walk_entries:
                            truncated = True
                            break
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            data_bytes += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            if truncated:
                break
        used_percent = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
        if not writable:
            status = 'read_only'
        elif usage.free < low_space_bytes or used_percent >= low_space_percent:
            status = 'low_space'
        else:
            status = 'healthy'
        return dict(
            observed_at=observed_at,
            available=True,
            writable=writable,
            status=status,
            path_label=label,
            total_bytes=int(usage.total),
            used_bytes=int(usage.used),
            free_bytes=int(usage.free),
            used_percent=used_percent,
            data_dir_bytes=int(data_bytes),
            low_space_bytes=int(low_space_bytes),
            low_space_percent=float(low_space_percent),
            scan_truncated=truncated,
        )
    except OSError:
        return dict(
            observed_at=observed_at,
            available=False,
            writable=False,
            status='unavailable',
            error='storage_unavailable',
            path_label=label,
        )


class DiagnosticsService:
    """Strictly read-only service producing tenant-isolated overviews and redacted diagnostics."""

    def __init__(
        self,
        store,
        enrollment=None,
        applications=None,
        contacts=None,
        chats=None,
        delivery=None,
        *,
        clock=None,
        offline_threshold_seconds: int = DEFAULT_OFFLINE_THRESHOLD_SECONDS,
        storage_path: Path | str | None = None,
        heartbeat_provider=None,
    ):
        self.store = store
        self.enrollment = enrollment or Enrollment(store)
        self.applications = applications or Applications(store)
        self.contacts = contacts or Contacts(store)
        self.chats = chats or Chats(store)
        self.delivery = delivery or Delivery(store)
        self.clock = clock or time.time
        self.offline_threshold_seconds = max(1, int(offline_threshold_seconds))
        self.storage_path = Path(storage_path) if storage_path is not None else Path(store.settings.data_dir)
        self.heartbeat_provider = heartbeat_provider

    @staticmethod
    def _table_exists(db, table_name: str) -> bool:
        row = db.execute("SELECT to_regclass(%s) AS name", (f'public.{table_name}',)).fetchone()
        return bool(row and row['name'])

    @staticmethod
    def _probe_column(db, table_name: str, column_name: str) -> bool:
        try:
            with db.transaction():
                db.execute(f'SELECT {column_name} FROM {table_name} WHERE 1=0').fetchall()
            return True
        except (psycopg.Error, sqlite3.Error):
            return False

    def _device_heartbeats(self, db, device_ids: list[str], user_id: str | None) -> dict[str, tuple[float | None, str]]:
        result: dict[str, tuple[float | None, str]] = {}
        if not device_ids:
            return result

        if self.heartbeat_provider is not None:
            provided = self.heartbeat_provider(list(device_ids)) or {}
            for dev_id in device_ids:
                raw = provided.get(dev_id)
                if raw is None:
                    continue
                if isinstance(raw, dict):
                    epoch = _parse_timestamp(raw.get('last_heartbeat_at') or raw.get('observed_at') or raw.get('at'))
                    src = str(raw.get('source') or 'heartbeat_provider')
                else:
                    epoch = _parse_timestamp(raw)
                    src = 'heartbeat_provider'
                if epoch is not None:
                    result[dev_id] = (epoch, src)

        if self._table_exists(db, 'w2f_device_heartbeats'):
            hb_col = None
            for cand in ('reported_at', 'observed_at', 'last_heartbeat_at', 'created_at'):
                if self._probe_column(db, 'w2f_device_heartbeats', cand):
                    hb_col = cand
                    break
            if hb_col:
                where = 'WHERE d.user_id = %s' if user_id is not None else ''
                params = (user_id,) if user_id is not None else ()
                rows = db.execute(
                    f'''SELECT h.device_id, MAX(h.{hb_col}) AS last_hb
                        FROM w2f_device_heartbeats h
                        JOIN w2f_devices d ON d.id = h.device_id
                        {where}
                        GROUP BY h.device_id''',
                    params,
                ).fetchall()
                for row in rows:
                    dev_id = str(row['device_id'])
                    epoch = _parse_timestamp(row['last_hb'])
                    if epoch is not None:
                        prev = result.get(dev_id)
                        if prev is None or prev[0] is None or epoch > prev[0]:
                            result[dev_id] = (epoch, 'heartbeat_table')

        if self._probe_column(db, 'w2f_devices', 'last_heartbeat_at'):
            where = 'WHERE user_id = %s' if user_id is not None else ''
            params = (user_id,) if user_id is not None else ()
            rows = db.execute(
                f'SELECT id, last_heartbeat_at FROM w2f_devices {where}',
                params,
            ).fetchall()
            for row in rows:
                dev_id = str(row['id'])
                epoch = _parse_timestamp(row['last_heartbeat_at'])
                if epoch is not None:
                    prev = result.get(dev_id)
                    if prev is None or prev[0] is None or epoch > prev[0]:
                        result[dev_id] = (epoch, 'device_heartbeat')

        # Fallback: infer last observed contact from latest ingested message timestamp.
        missing_ids = [dev_id for dev_id in device_ids if dev_id not in result]
        if missing_ids:
            where = 'WHERE d.user_id = %s' if user_id is not None else ''
            params = (user_id,) if user_id is not None else ()
            rows = db.execute(
                f'''SELECT b.device_id, MAX(m.received_at) AS last_rx
                    FROM w2f_messages m
                    JOIN w2f_bindings b ON b.id = m.binding_id
                    JOIN w2f_devices d ON d.id = b.device_id
                    {where}
                    GROUP BY b.device_id''',
                params,
            ).fetchall()
            for row in rows:
                dev_id = str(row['device_id'])
                if dev_id not in result:
                    epoch = _parse_timestamp(row['last_rx'])
                    if epoch is not None:
                        result[dev_id] = (epoch, 'ingest_fallback')

        return result

    def overview(self, user_id: str | None = None) -> dict:
        """Aggregate global or strictly tenant-scoped operational counts with observation timestamps."""
        scoped_user_id = identifier(user_id) if user_id is not None else None
        now_epoch = float(self.clock())
        observed_at = datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat()

        with self.store.connection(write=False) as db:
            target_user = user_row(db, scoped_user_id) if scoped_user_id is not None else None
            gen_row = db.execute('SELECT id FROM w2f_generation').fetchone()
            generation = str(gen_row['id']) if gen_row else None

            if scoped_user_id is not None:
                user_rows = [target_user]
            else:
                user_rows = db.execute(
                    'SELECT id, display_name, enabled, created_at FROM w2f_users ORDER BY created_at, id'
                ).fetchall()

            users_total = len(user_rows)
            users_enabled = sum(1 for u in user_rows if bool(u['enabled']))
            users_disabled = users_total - users_enabled

            # Devices (never select token_hash)
            dev_sql = '''SELECT d.id, d.user_id, d.source_account, d.auth_version,
                                d.enabled AS device_enabled, d.client_version, d.platform, d.registered_at,
                                u.enabled AS user_enabled
                         FROM w2f_devices d
                         JOIN w2f_users u ON u.id = d.user_id'''
            if scoped_user_id is not None:
                dev_rows = db.execute(dev_sql + ' WHERE d.user_id = %s ORDER BY d.registered_at, d.id', (scoped_user_id,)).fetchall()
            else:
                dev_rows = db.execute(dev_sql + ' ORDER BY d.registered_at, d.id').fetchall()

            device_ids = [str(d['id']) for d in dev_rows]
            heartbeats = self._device_heartbeats(db, device_ids, scoped_user_id)

            device_items = []
            dev_enabled_cnt = 0
            dev_active_cnt = 0
            dev_offline_cnt = 0
            dev_disabled_cnt = 0
            for d in dev_rows:
                dev_id = str(d['id'])
                d_enabled = bool(d['device_enabled'])
                u_enabled = bool(d['user_enabled'])
                effective_enabled = d_enabled and u_enabled
                hb_epoch, hb_source = heartbeats.get(dev_id, (None, 'none'))
                if not effective_enabled:
                    dev_disabled_cnt += 1
                    status = 'disabled'
                    status_note = 'authorization_revoked'
                else:
                    dev_enabled_cnt += 1
                    if hb_epoch is not None and (now_epoch - hb_epoch) <= self.offline_threshold_seconds:
                        dev_active_cnt += 1
                        status = 'active'
                        status_note = 'heartbeat_recent'
                    else:
                        dev_offline_cnt += 1
                        status = 'offline'
                        status_note = 'no_heartbeat_observed' if hb_epoch is None else 'heartbeat_stale'
                device_items.append(dict(
                    device_id=dev_id,
                    user_id=str(d['user_id']),
                    source_account=d['source_account'],
                    client_version=d['client_version'],
                    platform=d['platform'],
                    auth_version=int(d['auth_version']),
                    enabled=effective_enabled,
                    status=status,
                    status_note=status_note,
                    registered_at=_format_timestamp(d['registered_at']),
                    last_heartbeat_at=_format_timestamp(hb_epoch),
                    heartbeat_source=hb_source,
                    observed_at=observed_at,
                ))

            devices_summary = dict(
                observed_at=observed_at,
                enrolled=len(device_items),
                enabled=dev_enabled_cnt,
                active=dev_active_cnt,
                offline=dev_offline_cnt,
                disabled=dev_disabled_cnt,
                offline_threshold_seconds=self.offline_threshold_seconds,
                last_heartbeat_at=_max_iso_timestamp(item['last_heartbeat_at'] for item in device_items),
                items=device_items,
            )

            # Applications (never select secret_cipher; mask app_id)
            app_sql = '''SELECT id, user_id, app_id, display_name,
                                (secret_cipher IS NOT NULL) AS credential_configured,
                                revision, enabled, removed, checks, checked_at, created_at
                         FROM w2f_applications'''
            if scoped_user_id is not None:
                app_rows = db.execute(app_sql + ' WHERE user_id = %s ORDER BY created_at, id', (scoped_user_id,)).fetchall()
            else:
                app_rows = db.execute(app_sql + ' ORDER BY created_at, id').fetchall()

            app_items = []
            apps_enabled = 0
            apps_disabled = 0
            apps_removed = 0
            apps_checked = 0
            for a in app_rows:
                removed = bool(a['removed'])
                enabled = bool(a['enabled']) and not removed
                if removed:
                    apps_removed += 1
                    state = 'removed'
                elif enabled:
                    apps_enabled += 1
                    state = 'enabled'
                else:
                    apps_disabled += 1
                    state = 'disabled'
                if a['checked_at'] is not None:
                    apps_checked += 1
                app_items.append(dict(
                    application_id=str(a['id']),
                    user_id=str(a['user_id']),
                    masked_app_id=mask_app_id(a['app_id']),
                    display_name=a['display_name'],
                    credential_configured=bool(a['credential_configured']),
                    revision=int(a['revision']),
                    enabled=enabled,
                    removed=removed,
                    state=state,
                    checks=a['checks'],
                    checked_at=_format_timestamp(a['checked_at']),
                    observed_at=observed_at,
                ))

            apps_summary = dict(
                observed_at=observed_at,
                total=len(app_items),
                enabled=apps_enabled,
                disabled=apps_disabled,
                removed=apps_removed,
                checked=apps_checked,
                items=app_items,
            )

            # Contacts & pending senders (optional tables checked safely)
            contacts_per_user: dict[str, dict] = {}
            contacts_total = contacts_internal = contacts_external = contacts_archived = 0
            pending_unconfirmed = pending_confirmed = pending_ignored = 0
            wechat_identities = feishu_identities = 0

            if self._table_exists(db, 'w2f_contacts'):
                c_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                c_params = (scoped_user_id,) if scoped_user_id is not None else ()
                c_rows = db.execute(
                    f'''SELECT user_id,
                               COALESCE(SUM(CASE WHEN NOT archived THEN 1 ELSE 0 END), 0) AS active_total,
                               COALESCE(SUM(CASE WHEN NOT archived AND member_type = 'internal' THEN 1 ELSE 0 END), 0) AS internal_cnt,
                               COALESCE(SUM(CASE WHEN NOT archived AND member_type = 'external' THEN 1 ELSE 0 END), 0) AS external_cnt,
                               COALESCE(SUM(CASE WHEN archived THEN 1 ELSE 0 END), 0) AS archived_cnt
                        FROM w2f_contacts
                        {c_where}
                        GROUP BY user_id''',
                    c_params,
                ).fetchall()
                for r in c_rows:
                    uid = str(r['user_id'])
                    contacts_per_user[uid] = dict(
                        internal=int(r['internal_cnt'] or 0),
                        external=int(r['external_cnt'] or 0),
                        archived=int(r['archived_cnt'] or 0),
                        pending=0,
                    )
                    contacts_total += int(r['active_total'] or 0)
                    contacts_internal += int(r['internal_cnt'] or 0)
                    contacts_external += int(r['external_cnt'] or 0)
                    contacts_archived += int(r['archived_cnt'] or 0)

            if self._table_exists(db, 'w2f_pending_senders'):
                p_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                p_params = (scoped_user_id,) if scoped_user_id is not None else ()
                p_rows = db.execute(
                    f'''SELECT user_id,
                               COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_cnt,
                               COALESCE(SUM(CASE WHEN status = 'confirmed' THEN 1 ELSE 0 END), 0) AS confirmed_cnt,
                               COALESCE(SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END), 0) AS ignored_cnt
                        FROM w2f_pending_senders
                        {p_where}
                        GROUP BY user_id''',
                    p_params,
                ).fetchall()
                for r in p_rows:
                    uid = str(r['user_id'])
                    p_cnt = int(r['pending_cnt'] or 0)
                    contacts_per_user.setdefault(uid, dict(internal=0, external=0, archived=0, pending=0))['pending'] = p_cnt
                    pending_unconfirmed += p_cnt
                    pending_confirmed += int(r['confirmed_cnt'] or 0)
                    pending_ignored += int(r['ignored_cnt'] or 0)

            if self._table_exists(db, 'w2f_contact_wechat_identities'):
                w_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                w_params = (scoped_user_id,) if scoped_user_id is not None else ()
                wechat_identities = int(db.execute(
                    f'SELECT COUNT(*) AS cnt FROM w2f_contact_wechat_identities {w_where}', w_params
                ).fetchone()['cnt'] or 0)

            if self._table_exists(db, 'w2f_contact_feishu_identities'):
                f_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                f_params = (scoped_user_id,) if scoped_user_id is not None else ()
                feishu_identities = int(db.execute(
                    f'SELECT COUNT(*) AS cnt FROM w2f_contact_feishu_identities {f_where}', f_params
                ).fetchone()['cnt'] or 0)

            contacts_summary = dict(
                observed_at=observed_at,
                total=contacts_total,
                internal=contacts_internal,
                external=contacts_external,
                archived=contacts_archived,
                pending_unconfirmed=pending_unconfirmed,
                pending_confirmed=pending_confirmed,
                pending_ignored=pending_ignored,
                wechat_identities=wechat_identities,
                feishu_identities=feishu_identities,
            )

            # Bindings + per-binding message counts
            msg_stats_by_binding: dict[str, tuple[int, str | None]] = {}
            m_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
            m_params = (scoped_user_id,) if scoped_user_id is not None else ()
            msg_rows = db.execute(
                f'''SELECT binding_id, COUNT(*) AS cnt, MAX(received_at) AS last_rx
                    FROM w2f_messages {m_where}
                    GROUP BY binding_id''',
                m_params,
            ).fetchall()
            messages_archived = 0
            for r in msg_rows:
                cnt = int(r['cnt'] or 0)
                messages_archived += cnt
                msg_stats_by_binding[str(r['binding_id'])] = (cnt, _format_timestamp(r['last_rx']))

            bind_sql = '''SELECT b.id, d.user_id, b.device_id, d.source_account, b.talker,
                                 b.enabled AS collection_enabled, b.delivery_enabled,
                                 b.target_app_id, b.target_chat_id, b.pause_reason,
                                 b.last_sequence, b.last_local_id,
                                 d.enabled AS device_enabled, u.enabled AS user_enabled
                          FROM w2f_bindings b
                          JOIN w2f_devices d ON d.id = b.device_id
                          JOIN w2f_users u ON u.id = d.user_id'''
            if scoped_user_id is not None:
                bind_rows = db.execute(bind_sql + ' WHERE d.user_id = %s ORDER BY b.id', (scoped_user_id,)).fetchall()
            else:
                bind_rows = db.execute(bind_sql + ' ORDER BY b.id').fetchall()

            binding_items = []
            bind_col_on = 0
            bind_col_off = 0
            bind_del_on = 0
            bind_del_off = 0
            bind_configured_target = 0
            bind_paused_reconcile = 0
            for b in bind_rows:
                bid = str(b['id'])
                col_on = bool(b['collection_enabled']) and bool(b['device_enabled']) and bool(b['user_enabled'])
                del_on = bool(b['delivery_enabled']) and col_on
                if col_on:
                    bind_col_on += 1
                else:
                    bind_col_off += 1
                if del_on:
                    bind_del_on += 1
                else:
                    bind_del_off += 1
                if b['target_app_id'] and b['target_chat_id']:
                    bind_configured_target += 1
                if b['pause_reason'] == 'unknown_expired':
                    bind_paused_reconcile += 1
                b_msgs, b_last_rx = msg_stats_by_binding.get(bid, (0, None))
                binding_items.append(dict(
                    binding_id=bid,
                    user_id=str(b['user_id']),
                    device_id=str(b['device_id']),
                    source_account=b['source_account'],
                    talker=b['talker'],
                    collection_enabled=col_on,
                    delivery_enabled=del_on,
                    masked_target_app_id=mask_app_id(b['target_app_id']),
                    target_chat_id=b['target_chat_id'],
                    pause_reason=b['pause_reason'],
                    last_sequence=int(b['last_sequence']),
                    last_local_id=int(b['last_local_id']),
                    archived_messages=b_msgs,
                    last_received_at=b_last_rx,
                    observed_at=observed_at,
                ))

            bindings_summary = dict(
                observed_at=observed_at,
                total=len(binding_items),
                collection_enabled=bind_col_on,
                collection_disabled=bind_col_off,
                delivery_enabled=bind_del_on,
                delivery_paused=bind_del_off,
                configured_target=bind_configured_target,
                paused_reconcile_required=bind_paused_reconcile,
                items=binding_items,
            )

            # Delivery jobs and parts (never select payload/message JSON)
            job_sql = '''SELECT m.user_id, j.state, j.failure_code,
                                EXISTS(SELECT 1 FROM w2f_delivery_parts p WHERE p.event_id = j.event_id) AS has_parts
                         FROM w2f_delivery_jobs j
                         JOIN w2f_messages m ON m.event_id = j.event_id'''
            if scoped_user_id is not None:
                job_rows = db.execute(job_sql + ' WHERE m.user_id = %s', (scoped_user_id,)).fetchall()
            else:
                job_rows = db.execute(job_sql).fetchall()

            job_counts = dict(pending=0, awaiting_media=0, sending=0, retry=0, sent=0, failed=0, needs_reconcile=0)
            unsplit_queued_jobs = 0
            unsplit_failed_jobs = 0
            unsplit_unknown_jobs = 0
            failure_codes: dict[str, int] = {}
            per_user_delivery: dict[str, dict] = {}

            for r in job_rows:
                uid = str(r['user_id'])
                st = r['state']
                has_parts = bool(r['has_parts'])
                if r['failure_code']:
                    fc = str(r['failure_code'])
                    failure_codes[fc] = failure_codes.get(fc, 0) + 1
                if st == 'unknown':
                    job_counts['needs_reconcile'] += 1
                    if not has_parts:
                        unsplit_unknown_jobs += 1
                elif st in job_counts:
                    job_counts[st] += 1
                    if not has_parts and st in {'pending', 'awaiting_media', 'sending', 'retry'}:
                        unsplit_queued_jobs += 1
                    elif not has_parts and st == 'failed':
                        unsplit_failed_jobs += 1

                if not has_parts:
                    u_del = per_user_delivery.setdefault(uid, dict(queued=0, sent=0, failed=0, needs_reconcile=0))
                    if st in {'pending', 'awaiting_media', 'sending', 'retry'}:
                        u_del['queued'] += 1
                    elif st == 'failed':
                        u_del['failed'] += 1
                    elif st == 'unknown':
                        u_del['needs_reconcile'] += 1

            part_sql = '''SELECT m.user_id, p.state, p.failure_code
                          FROM w2f_delivery_parts p
                          JOIN w2f_messages m ON m.event_id = p.event_id'''
            if scoped_user_id is not None:
                part_rows = db.execute(part_sql + ' WHERE m.user_id = %s', (scoped_user_id,)).fetchall()
            else:
                part_rows = db.execute(part_sql).fetchall()

            part_counts = dict(pending=0, sending=0, retry=0, sent=0, failed=0, needs_reconcile=0)
            for r in part_rows:
                uid = str(r['user_id'])
                st = r['state']
                if r['failure_code']:
                    fc = str(r['failure_code'])
                    failure_codes[fc] = failure_codes.get(fc, 0) + 1
                u_del = per_user_delivery.setdefault(uid, dict(queued=0, sent=0, failed=0, needs_reconcile=0))
                if st == 'unknown':
                    part_counts['needs_reconcile'] += 1
                    u_del['needs_reconcile'] += 1
                elif st in part_counts:
                    part_counts[st] += 1
                    if st in {'pending', 'sending', 'retry'}:
                        u_del['queued'] += 1
                    elif st == 'sent':
                        u_del['sent'] += 1
                    elif st == 'failed':
                        u_del['failed'] += 1

            # Chat creations summary (optional table)
            cc_counts = dict(creating=0, created=0, failed=0, needs_reconcile=0, reconciled=0)
            cc_per_user_reconcile: dict[str, int] = {}
            if self._table_exists(db, 'w2f_chat_creations'):
                cc_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                cc_params = (scoped_user_id,) if scoped_user_id is not None else ()
                cc_rows = db.execute(
                    f'SELECT user_id, status FROM w2f_chat_creations {cc_where}',
                    cc_params,
                ).fetchall()
                for r in cc_rows:
                    st = r['status']
                    if st in cc_counts:
                        cc_counts[st] += 1
                    if st == 'needs_reconcile':
                        uid = str(r['user_id'])
                        cc_per_user_reconcile[uid] = cc_per_user_reconcile.get(uid, 0) + 1

            chat_creations_summary = dict(
                observed_at=observed_at,
                total=sum(cc_counts.values()),
                **cc_counts,
            )

            # Slice 2 media attachments & placeholder repair jobs (never select storage_relpath or filenames)
            media_counts = dict(awaiting_upload=0, stored=0, missing=0, too_large=0, failed=0)
            media_thumbnail_only = 0
            media_stored_bytes = 0
            media_job_counts = dict(pending=0, placeholder=0, resolved=0, failed=0)
            media_per_user: dict[str, dict] = {}

            if self._table_exists(db, 'w2f_media_attachments'):
                ma_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                ma_params = (scoped_user_id,) if scoped_user_id is not None else ()
                ma_rows = db.execute(
                    f'''SELECT user_id,
                               COALESCE(SUM(CASE WHEN status = 'awaiting_upload' THEN 1 ELSE 0 END), 0) AS awaiting_upload_cnt,
                               COALESCE(SUM(CASE WHEN status = 'stored' THEN 1 ELSE 0 END), 0) AS stored_cnt,
                               COALESCE(SUM(CASE WHEN status = 'missing' THEN 1 ELSE 0 END), 0) AS missing_cnt,
                               COALESCE(SUM(CASE WHEN status = 'too_large' THEN 1 ELSE 0 END), 0) AS too_large_cnt,
                               COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed_cnt,
                               COALESCE(SUM(CASE WHEN status = 'stored' AND thumbnail_only THEN 1 ELSE 0 END), 0) AS thumb_cnt,
                               COALESCE(SUM(CASE WHEN status = 'stored' THEN byte_size ELSE 0 END), 0) AS stored_bytes
                        FROM w2f_media_attachments
                        {ma_where}
                        GROUP BY user_id''',
                    ma_params,
                ).fetchall()
                for r in ma_rows:
                    uid = str(r['user_id'])
                    awaiting_cnt = int(r['awaiting_upload_cnt'] or 0)
                    stored_cnt = int(r['stored_cnt'] or 0)
                    missing_cnt = int(r['missing_cnt'] or 0)
                    too_large_cnt = int(r['too_large_cnt'] or 0)
                    failed_cnt = int(r['failed_cnt'] or 0)
                    thumb_cnt = int(r['thumb_cnt'] or 0)
                    stored_b = int(r['stored_bytes'] or 0)
                    media_counts['awaiting_upload'] += awaiting_cnt
                    media_counts['stored'] += stored_cnt
                    media_counts['missing'] += missing_cnt
                    media_counts['too_large'] += too_large_cnt
                    media_counts['failed'] += failed_cnt
                    media_thumbnail_only += thumb_cnt
                    media_stored_bytes += stored_b
                    u_media = media_per_user.setdefault(
                        uid,
                        dict(stored=0, awaiting_upload=0, placeholder_jobs=0, stored_bytes=0),
                    )
                    u_media['stored'] += stored_cnt
                    u_media['awaiting_upload'] += awaiting_cnt
                    u_media['stored_bytes'] += stored_b

            if self._table_exists(db, 'w2f_media_jobs'):
                mj_where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                mj_params = (scoped_user_id,) if scoped_user_id is not None else ()
                mj_rows = db.execute(
                    f'''SELECT user_id, status, COUNT(*) AS cnt
                        FROM w2f_media_jobs
                        {mj_where}
                        GROUP BY user_id, status''',
                    mj_params,
                ).fetchall()
                for r in mj_rows:
                    uid = str(r['user_id'])
                    st = r['status']
                    cnt = int(r['cnt'] or 0)
                    if st in media_job_counts:
                        media_job_counts[st] += cnt
                    if st == 'placeholder':
                        u_media = media_per_user.setdefault(
                            uid,
                            dict(stored=0, awaiting_upload=0, placeholder_jobs=0, stored_bytes=0),
                        )
                        u_media['placeholder_jobs'] += cnt

            media_summary = dict(
                observed_at=observed_at,
                total=sum(media_counts.values()),
                **media_counts,
                thumbnail_only=media_thumbnail_only,
                stored_bytes=media_stored_bytes,
                jobs=dict(total=sum(media_job_counts.values()), **media_job_counts),
            )

            parts_queued = part_counts['pending'] + part_counts['sending'] + part_counts['retry']
            jobs_queued = (
                job_counts['pending']
                + job_counts['awaiting_media']
                + job_counts['sending']
                + job_counts['retry']
            )

            delivery_summary = dict(
                observed_at=observed_at,
                messages_archived=messages_archived,
                queued=parts_queued + unsplit_queued_jobs,
                sent=part_counts['sent'],
                failed=part_counts['failed'] + unsplit_failed_jobs,
                needs_reconcile=part_counts['needs_reconcile'] + unsplit_unknown_jobs,
                chat_creations_needs_reconcile=cc_counts['needs_reconcile'],
                jobs=dict(total=len(job_rows), queued=jobs_queued, **job_counts),
                parts=dict(
                    total=len(part_rows),
                    queued=parts_queued,
                    unsplit_queued_jobs=unsplit_queued_jobs,
                    **part_counts,
                ),
                failure_codes=dict(sorted(failure_codes.items())),
            )

            storage_summary = collect_storage_summary(self.storage_path, observed_at)

            result = dict(
                observed_at=observed_at,
                scope='user' if scoped_user_id is not None else 'global',
                user_id=scoped_user_id,
                environment=self.store.settings.environment,
                release=self.store.settings.release,
                generation=generation,
                users=dict(
                    observed_at=observed_at,
                    total=users_total,
                    enabled=users_enabled,
                    disabled=users_disabled,
                ),
                devices=devices_summary,
                applications=apps_summary,
                contacts=contacts_summary,
                bindings=bindings_summary,
                delivery=delivery_summary,
                media=media_summary,
                chat_creations=chat_creations_summary,
                storage=storage_summary,
            )

            if scoped_user_id is not None and target_user is not None:
                result['user'] = dict(
                    user_id=str(target_user['id']),
                    display_name=target_user['display_name'],
                    enabled=bool(target_user['enabled']),
                    created_at=_format_timestamp(target_user['created_at']),
                )
            else:
                per_user = []
                for u in user_rows:
                    uid = str(u['id'])
                    u_devs = [d for d in device_items if d['user_id'] == uid]
                    u_apps = [a for a in app_items if a['user_id'] == uid]
                    u_binds = [b for b in binding_items if b['user_id'] == uid]
                    u_contacts = contacts_per_user.get(uid, dict(internal=0, external=0, archived=0, pending=0))
                    u_del = per_user_delivery.get(uid, dict(queued=0, sent=0, failed=0, needs_reconcile=0))
                    u_media = media_per_user.get(uid, dict(stored=0, awaiting_upload=0, placeholder_jobs=0, stored_bytes=0))
                    per_user.append(dict(
                        user_id=uid,
                        display_name=u['display_name'],
                        enabled=bool(u['enabled']),
                        created_at=_format_timestamp(u['created_at']),
                        devices_enrolled=len(u_devs),
                        devices_active=sum(1 for d in u_devs if d['status'] == 'active'),
                        devices_offline=sum(1 for d in u_devs if d['status'] == 'offline'),
                        devices_disabled=sum(1 for d in u_devs if d['status'] == 'disabled'),
                        last_heartbeat_at=_max_iso_timestamp(d['last_heartbeat_at'] for d in u_devs),
                        apps_total=len(u_apps),
                        apps_enabled=sum(1 for a in u_apps if a['enabled']),
                        contacts_internal=u_contacts['internal'],
                        contacts_external=u_contacts['external'],
                        contacts_pending=u_contacts['pending'],
                        bindings_total=len(u_binds),
                        bindings_collection_enabled=sum(1 for b in u_binds if b['collection_enabled']),
                        bindings_delivery_enabled=sum(1 for b in u_binds if b['delivery_enabled']),
                        messages_archived=sum(b['archived_messages'] for b in u_binds),
                        delivery_queued=u_del['queued'],
                        delivery_sent=u_del['sent'],
                        delivery_failed=u_del['failed'],
                        delivery_needs_reconcile=u_del['needs_reconcile'],
                        chat_creations_needs_reconcile=cc_per_user_reconcile.get(uid, 0),
                        media_stored=u_media['stored'],
                        media_awaiting_upload=u_media['awaiting_upload'],
                        media_placeholder_jobs=u_media['placeholder_jobs'],
                        media_stored_bytes=u_media['stored_bytes'],
                    ))
                result['per_user'] = per_user

            return result

    def export_sanitized_bundle(self, user_id: str | None = None, extra: dict | None = None) -> dict:
        """Build a self-contained, recursively redacted diagnostics bundle safe for sharing."""
        scoped_user_id = identifier(user_id) if user_id is not None else None
        overview_data = self.overview(user_id=scoped_user_id)
        exported_at = datetime.fromtimestamp(float(self.clock()), tz=timezone.utc).isoformat()

        audit_summary = dict(total_events=0, by_action={}, last_event_at=None)
        with self.store.connection(write=False) as db:
            if self._table_exists(db, 'w2f_admin_audit'):
                where = 'WHERE user_id = %s' if scoped_user_id is not None else ''
                params = (scoped_user_id,) if scoped_user_id is not None else ()
                rows = db.execute(
                    f'''SELECT action, COUNT(*) AS cnt, MAX(created_at) AS last_at
                        FROM w2f_admin_audit {where}
                        GROUP BY action ORDER BY action''',
                    params,
                ).fetchall()
                by_action = {}
                last_timestamps = []
                total_events = 0
                for r in rows:
                    cnt = int(r['cnt'] or 0)
                    total_events += cnt
                    by_action[str(r['action'])] = cnt
                    last_timestamps.append(r['last_at'])
                audit_summary = dict(
                    total_events=total_events,
                    by_action=by_action,
                    last_event_at=_max_iso_timestamp(last_timestamps),
                )

        bundle = dict(
            bundle_version=BUNDLE_VERSION,
            exported_at=exported_at,
            observed_at=overview_data['observed_at'],
            scope=overview_data['scope'],
            user_id=overview_data['user_id'],
            redaction_policy=dict(
                redacted_keys=['secret', 'token', 'password', 'cookie', 'authorization', 'content', 'text', 'body'],
                masks_app_ids=True,
                redacts_credentials=True,
                excludes_message_payloads=True,
            ),
            overview=overview_data,
            audit_summary=audit_summary,
        )
        if extra is not None:
            bundle['supplemental'] = extra
        return sanitize_diagnostics_value(bundle)

    def export_sanitized_json(self, user_id: str | None = None, extra: dict | None = None, indent: int = 2) -> str:
        """Render export_sanitized_bundle() as deterministic UTF-8 JSON."""
        import json
        bundle = self.export_sanitized_bundle(user_id=user_id, extra=extra)
        # Validate JSON safety using w2f_protocol.ingest.encode first, then format cleanly.
        encode(bundle)
        return json.dumps(bundle, ensure_ascii=False, indent=indent, sort_keys=True)
