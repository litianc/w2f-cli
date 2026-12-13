"""Administrator-managed users and one-time device registration."""
import hashlib
import secrets
import uuid

from cloud.store import StoreError
from w2f_protocol.ingest import VERSION, ProtocolError, identifier, text

MIGRATION = '''
ALTER TABLE w2f_users ADD COLUMN display_name text NOT NULL DEFAULT '';
ALTER TABLE w2f_users ADD COLUMN created_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE w2f_devices ADD COLUMN client_version text NOT NULL DEFAULT 'legacy';
ALTER TABLE w2f_devices ADD COLUMN platform text NOT NULL DEFAULT 'unknown';
ALTER TABLE w2f_devices ADD COLUMN registered_at timestamptz NOT NULL DEFAULT now();
CREATE TABLE w2f_enrollment_codes(id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES w2f_users(id),
    code_hash text NOT NULL UNIQUE, expires_at timestamptz NOT NULL,
    revoked boolean NOT NULL DEFAULT false, device_id uuid REFERENCES w2f_devices(id),
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE w2f_admin_audit(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES w2f_users(id), actor text NOT NULL,
    action text NOT NULL, object_id uuid NOT NULL, reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE w2f_admin_schema(version integer PRIMARY KEY);
INSERT INTO w2f_admin_schema VALUES(1);
'''


def migrate(db):
    exists = db.execute("SELECT to_regclass('public.w2f_admin_schema') AS name").fetchone()['name']
    if not exists:
        db.execute(MIGRATION)
    elif db.execute('SELECT version FROM w2f_admin_schema').fetchall() != [{'version':1}]:
        raise StoreError('admin_schema_version',503)


def audit(db, user_id, actor, action, object_id, reason):
    db.execute('INSERT INTO w2f_admin_audit(user_id,actor,action,object_id,reason) VALUES(%s,%s,%s,%s,%s)',
               (user_id,actor,action,object_id,reason))


def user_row(db, user_id, enabled=False):
    identifier(user_id)
    row = db.execute('SELECT id,display_name,enabled,created_at FROM w2f_users WHERE id=%s', (user_id,)).fetchone()
    if not row:
        raise StoreError('not_found',404)
    if enabled and not row['enabled']:
        raise StoreError('user_disabled')
    return row


class Enrollment:
    def __init__(self, store):
        self.store = store

    def create_user(self, request_id, display_name, actor):
        identifier(request_id)
        if not text(display_name,128):
            raise ProtocolError('Invalid display name')
        with self.store.connection(write=True) as db:
            old = db.execute('SELECT display_name FROM w2f_users WHERE id=%s', (request_id,)).fetchone()
            if old and old['display_name'] != display_name:
                raise StoreError('request_conflict',409)
            if not old:
                db.execute('INSERT INTO w2f_users(id,display_name) VALUES(%s,%s)',(request_id,display_name))
                audit(db,request_id,actor,'user_created',request_id,'管理员开户')
            row = user_row(db,request_id)
        return row

    def users(self, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            rows = db.execute('SELECT id,display_name,enabled,created_at FROM w2f_users '+
                              ('WHERE id>%s ' if after else '')+'ORDER BY id LIMIT %s',
                              (after,limit+1) if after else (limit+1,)).fetchall()
        return dict(users=rows[:limit],next_after=str(rows[limit-1]['id']) if len(rows)>limit else None)

    def user(self, user_id):
        with self.store.connection() as db:
            return user_row(db,user_id)

    def create_code(self, user_id, request_id, actor):
        identifier(request_id)
        code = secrets.token_urlsafe(32)
        with self.store.connection(write=True) as db:
            user_row(db,user_id,enabled=True)
            old = db.execute('SELECT user_id FROM w2f_enrollment_codes WHERE id=%s',(request_id,)).fetchone()
            if old:
                if str(old['user_id']) != user_id:
                    raise StoreError('request_conflict',409)
                # The original code is never stored. A lost response can be
                # reconciled/revoked by ID, rather than minting a second code.
                return dict(id=request_id,state='already_issued',code=None)
            db.execute("INSERT INTO w2f_enrollment_codes(id,user_id,code_hash,expires_at) VALUES(%s,%s,%s,now()+interval '24 hours')",
                       (request_id,user_id,hashlib.sha256(code.encode()).hexdigest()))
            audit(db,user_id,actor,'code_created',request_id,'设备登记，24 小时内有效')
        return dict(id=request_id,state='available',code=code)

    def codes(self, user_id, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db,user_id)
            rows = db.execute('''SELECT id,expires_at,created_at,device_id,
                CASE WHEN device_id IS NOT NULL THEN 'consumed' WHEN revoked THEN 'revoked'
                WHEN expires_at<=now() THEN 'expired' ELSE 'available' END AS state
                FROM w2f_enrollment_codes WHERE user_id=%s '''+
                ('AND id>%s ' if after else '')+'ORDER BY id LIMIT %s',
                (user_id,after,limit+1) if after else (user_id,limit+1)).fetchall()
        return dict(codes=rows[:limit],next_after=str(rows[limit-1]['id']) if len(rows)>limit else None)

    def revoke_code(self, user_id, code_id, reason, actor):
        identifier(code_id)
        if not text(reason,512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db,user_id)
            row = db.execute('SELECT * FROM w2f_enrollment_codes WHERE id=%s AND user_id=%s',
                             (code_id,user_id)).fetchone()
            if not row:
                raise StoreError('not_found',404)
            if row['device_id']:
                raise StoreError('code_already_consumed',409)
            if not row['revoked']:
                db.execute('UPDATE w2f_enrollment_codes SET revoked=true WHERE id=%s',(code_id,))
                audit(db,user_id,actor,'code_revoked',code_id,reason)
        return dict(id=code_id,state='revoked')

    def devices(self, user_id, after=None, limit=50):
        if after:
            identifier(after)
        if not 1 <= limit <= 100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db,user_id)
            rows = db.execute('''SELECT id,user_id,source_account,enabled,auth_version,client_version,platform,registered_at
                FROM w2f_devices WHERE user_id=%s '''+('AND id>%s ' if after else '')+'ORDER BY id LIMIT %s',
                (user_id,after,limit+1) if after else (user_id,limit+1)).fetchall()
        return dict(devices=rows[:limit],next_after=str(rows[limit-1]['id']) if len(rows)>limit else None)

    def _registration(self, db, device):
        configured = db.execute('SELECT 1 FROM w2f_bindings WHERE device_id=%s LIMIT 1',(device['id'],)).fetchone()
        return dict(enrolled=True,protocol=VERSION,device_id=str(device['id']),user_id=str(device['user_id']),
                    source_account=device['source_account'],auth_version=device['auth_version'],
                    client_version=device['client_version'],platform=device['platform'],registered_at=device['registered_at'],
                    configuration_status='operator_configured' if configured else 'awaiting_configuration')

    def enroll(self, code, device_id, source_account, token, client_version, platform):
        identifier(device_id)
        if (not text(code,128) or not 32 <= len(code) <= 128 or not text(token,128)
                or not 32 <= len(token) <= 128 or not text(source_account)
                or not text(client_version,64) or not isinstance(platform,str) or platform not in {'darwin','win32','linux'}):
            raise ProtocolError('Invalid enrollment')
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT *,expires_at>now() AS unexpired FROM w2f_enrollment_codes WHERE code_hash=%s',
                             (hashlib.sha256(code.encode()).hexdigest(),)).fetchone()
            if not row:
                raise StoreError('enrollment_code_unavailable')
            if row['device_id']:
                device = self.store._authenticate(db,token)
                if (str(row['device_id']) != device_id or str(device['id']) != device_id
                        or row['user_id'] != device['user_id'] or device['source_account'] != source_account
                        or device['client_version'] != client_version or device['platform'] != platform):
                    raise StoreError('enrollment_conflict',409)
                result = self._registration(db,device)
            else:
                if row['revoked'] or not row['unexpired']:
                    raise StoreError('enrollment_code_unavailable')
                user_row(db,str(row['user_id']),enabled=True)
                if db.execute('SELECT 1 FROM w2f_devices WHERE id=%s',(device_id,)).fetchone():
                    raise StoreError('device_identity_conflict',409)
                # Enrollment never performs a handover. Even disabled historical
                # devices require the later explicit reconciliation workflow.
                if db.execute('SELECT 1 FROM w2f_devices WHERE source_account=%s',(source_account,)).fetchone():
                    raise StoreError('account_requires_handover',409)
                device = db.execute('''INSERT INTO w2f_devices(id,user_id,source_account,token_hash,client_version,platform)
                    VALUES(%s,%s,%s,%s,%s,%s) RETURNING *''',
                    (device_id,row['user_id'],source_account,hashlib.sha256(token.encode()).hexdigest(),client_version,platform)).fetchone()
                db.execute('UPDATE w2f_enrollment_codes SET device_id=%s WHERE id=%s',(device_id,row['id']))
                audit(db,row['user_id'],'device:'+device_id,'device_enrolled',device_id,'一次性接入码已消费')
                result = self._registration(db,device)
        return result

    def registration(self, token):
        with self.store.connection() as db:
            return self._registration(db,self.store._authenticate(db,token))

    def disable(self, kind, user_id, value, reason, actor):
        identifier(value)
        if not text(reason,512):
            raise ProtocolError('A reason is required')
        with self.store.connection(write=True) as db:
            user_row(db,user_id)
            if kind == 'device':
                row = db.execute('SELECT enabled FROM w2f_devices WHERE id=%s AND user_id=%s',(value,user_id)).fetchone()
                if not row:
                    raise StoreError('not_found',404)
                if row['enabled']:
                    db.execute('UPDATE w2f_devices SET enabled=false,auth_version=auth_version+1 WHERE id=%s',(value,))
                    audit(db,user_id,actor,'device_disabled',value,reason)
            else:
                row = user_row(db,user_id)
                if row['enabled']:
                    db.execute('UPDATE w2f_users SET enabled=false WHERE id=%s',(user_id,))
                    db.execute('UPDATE w2f_devices SET enabled=false,auth_version=auth_version+1 WHERE user_id=%s AND enabled',(user_id,))
                    audit(db,user_id,actor,'user_disabled',user_id,reason)
        return dict(id=value,enabled=False)

    def history(self, user_id, after=0, limit=50):
        if after<0 or not 1<=limit<=100:
            raise ProtocolError('Invalid page')
        with self.store.connection() as db:
            user_row(db,user_id)
            rows = db.execute('SELECT id,actor,action,object_id,reason,created_at FROM w2f_admin_audit WHERE user_id=%s AND id>%s ORDER BY id LIMIT %s',
                              (user_id,after,limit+1)).fetchall()
        return dict(audit=rows[:limit],next_after=rows[limit-1]['id'] if len(rows)>limit else None)
