"""Owner-scoped cloud applications; plaintext credentials never leave the service boundary."""
import base64
import hashlib
import re
import os
from contextlib import contextmanager

from psycopg.types.json import Jsonb

from cryptography.fernet import Fernet, InvalidToken

from cloud.enrollment import audit, user_row
from cloud.store import LOCK, StoreError
from cloud.feishu import DeliveryError, Feishu
from w2f_protocol.ingest import ProtocolError, identifier, text

MIGRATION = '''
CREATE TABLE w2f_applications(id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES w2f_users(id),
    app_id text NOT NULL UNIQUE, display_name text NOT NULL,
    secret_cipher text, revision bigint NOT NULL DEFAULT 1,
    enabled boolean NOT NULL DEFAULT true, removed boolean NOT NULL DEFAULT false,
    checks jsonb, checked_at timestamptz, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE w2f_applications_schema(version integer PRIMARY KEY);
INSERT INTO w2f_applications_schema VALUES(1);
'''
COLUMNS = 'id,user_id,app_id,display_name,(secret_cipher IS NOT NULL) AS secret_configured,revision,enabled,removed,checks,checked_at,created_at'


def migrate(db):
    if not db.execute("SELECT to_regclass('public.w2f_applications_schema') AS name").fetchone()['name']:
        db.execute(MIGRATION)
    elif db.execute('SELECT version FROM w2f_applications_schema').fetchall() != [{'version':1}]:
        raise StoreError('applications_schema_version',503)


def valid_credentials(app_id, app_secret):
    if not isinstance(app_id,str) or not re.fullmatch(r'cli_[A-Za-z0-9_]{1,128}',app_id):
        raise ProtocolError('Invalid application identity')
    if not isinstance(app_secret,str) or not re.fullmatch(r'[\x21-\x7e]{12,512}',app_secret):
        raise ProtocolError('Invalid application credential')


def application_lock(app_id):
    return int.from_bytes(hashlib.sha256(('w2f-app:'+app_id).encode()).digest()[:8],'big',signed=True)


def revision(value):
    if type(value) is not int or value<1:
        raise ProtocolError('Invalid application revision')


class Applications:
    def __init__(self, store):
        self.store=store
        # A database dump contains ciphertext only. The independent runtime's
        # random DB password is restored separately and must not be rotated
        # without decrypting/re-encrypting credentials with the previous key.
        key=hashlib.sha256(b'w2f-v040-app-secret-v1\0'+store.settings.database_password.encode()).digest()
        self.cipher=Fernet(base64.urlsafe_b64encode(key))

    def _row(self, db, user_id, application_id):
        identifier(application_id)
        row=db.execute('SELECT '+COLUMNS+' FROM w2f_applications WHERE id=%s AND user_id=%s',
                       (application_id,user_id)).fetchone()
        if not row:
            raise StoreError('not_found',404)
        return row

    def _mutable(self, db, user_id, application_id, expected_revision):
        current=self._row(db,user_id,application_id)
        if current['removed']:
            raise StoreError('application_removed',409)
        if current['revision']!=expected_revision:
            raise StoreError('application_changed',409)
        return current

    @contextmanager
    def _write(self, app_id):
        # Both sender and administrator acquire app before global lock. The
        # administrator waits for any already-started send and its receipt.
        with self.store.connection() as db:
            db.execute('SELECT pg_advisory_xact_lock(%s)',(application_lock(app_id),))
            db.execute('SELECT pg_advisory_xact_lock(%s)',(LOCK,))
            yield db

    def get(self, user_id, application_id):
        with self.store.connection() as db:
            user_row(db,user_id)
            return self._row(db,user_id,application_id)

    def list(self, user_id, after=None, limit=50):
        if after:
            identifier(after)
        if not 1<=limit<=100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            user_row(db,user_id)
            rows=db.execute('SELECT '+COLUMNS+' FROM w2f_applications WHERE user_id=%s '+
                ('AND id>%s ' if after else '')+'ORDER BY id LIMIT %s',
                (user_id,after,limit+1) if after else (user_id,limit+1)).fetchall()
        return dict(apps=rows[:limit],next_after=str(rows[limit-1]['id']) if len(rows)>limit else None)

    def create(self, user_id, request_id, app_id, app_secret, display_name, actor):
        identifier(request_id)
        valid_credentials(app_id,app_secret)
        if not text(display_name,128):
            raise ProtocolError('Invalid display name')
        with self._write(app_id) as db:
            user_row(db,user_id,enabled=True)
            foreign=db.execute('''SELECT 1 FROM w2f_bindings b JOIN w2f_devices d ON d.id=b.device_id
                WHERE b.target_app_id=%s AND d.user_id<>%s LIMIT 1''',(app_id,user_id)).fetchone()
            if foreign:
                raise StoreError('application_conflict',409)
            old=db.execute('SELECT * FROM w2f_applications WHERE id=%s OR app_id=%s',(request_id,app_id)).fetchone()
            if old:
                try:
                    same=(str(old['id'])==request_id and str(old['user_id'])==user_id and old['app_id']==app_id
                        and old['display_name']==display_name and not old['removed']
                        and self.cipher.decrypt(old['secret_cipher'].encode()).decode()==app_secret)
                except (InvalidToken,AttributeError):
                    same=False
                if not same:
                    raise StoreError('application_conflict',409)
            else:
                db.execute('INSERT INTO w2f_applications(id,user_id,app_id,display_name,secret_cipher) VALUES(%s,%s,%s,%s,%s)',
                    (request_id,user_id,app_id,display_name,self.cipher.encrypt(app_secret.encode()).decode()))
                audit(db,user_id,actor,'application_created',request_id,'登记飞书应用')
            return self._row(db,user_id,request_id)

    def update(self, user_id, application_id, expected_revision, app_secret, display_name, actor):
        application=self.get(user_id,application_id)
        revision(expected_revision)
        valid_credentials(application['app_id'],app_secret)
        if not text(display_name,128):
            raise ProtocolError('Invalid display name')
        with self._write(application['app_id']) as db:
            user_row(db,user_id,enabled=True)
            self._mutable(db,user_id,application_id,expected_revision)
            db.execute('''UPDATE w2f_applications SET display_name=%s,secret_cipher=%s,revision=revision+1,
                checks=NULL,checked_at=NULL WHERE id=%s''',
                (display_name,self.cipher.encrypt(app_secret.encode()).decode(),application_id))
            audit(db,user_id,actor,'application_credentials_updated',application_id,'更新同一应用的凭据与显示名')
            return self._row(db,user_id,application_id)

    def state(self, user_id, application_id, action, expected_revision, reason, actor):
        application=self.get(user_id,application_id)
        revision(expected_revision)
        if not isinstance(action,str) or action not in {'enable','disable','remove'} or not text(reason,512):
            raise ProtocolError('Invalid application operation')
        with self._write(application['app_id']) as db:
            user_row(db,user_id,enabled=action=='enable')
            current=self._mutable(db,user_id,application_id,expected_revision)
            enabled=action=='enable'
            if action=='remove' or current['enabled']!=enabled:
                db.execute('''UPDATE w2f_applications SET enabled=%s,removed=%s,revision=revision+1,
                    secret_cipher=CASE WHEN %s THEN NULL ELSE secret_cipher END,checks=NULL,checked_at=NULL WHERE id=%s''',
                    (enabled,action=='remove',action=='remove',application_id))
                name={'enable':'application_enabled','disable':'application_disabled','remove':'application_removed'}[action]
                audit(db,user_id,actor,name,application_id,reason)
            return self._row(db,user_id,application_id)

    def bindings(self, user_id, application_id, after=None, limit=50):
        application=self.get(user_id,application_id)
        if after:
            identifier(after)
        if not 1<=limit<=100:
            raise ProtocolError('Invalid page size')
        with self.store.connection() as db:
            rows=db.execute('''SELECT b.id,b.talker,b.target_chat_id,b.enabled,b.delivery_enabled,b.pause_reason,
                (SELECT count(*) FROM w2f_delivery_jobs j WHERE j.binding_id=b.id AND j.state<>'sent') AS pending,
                (SELECT count(*) FROM w2f_delivery_jobs j WHERE j.binding_id=b.id AND j.state='unknown') AS unknown
                FROM w2f_bindings b JOIN w2f_devices d ON d.id=b.device_id
                WHERE b.target_app_id=%s AND d.user_id=%s '''+('AND b.id>%s ' if after else '')+'ORDER BY b.id LIMIT %s',
                (application['app_id'],user_id,after,limit+1) if after else (application['app_id'],user_id,limit+1)).fetchall()
            total=db.execute('''SELECT count(*) AS count FROM w2f_bindings b JOIN w2f_devices d ON d.id=b.device_id
                WHERE b.target_app_id=%s AND d.user_id=%s''',(application['app_id'],user_id)).fetchone()['count']
        return dict(bindings=rows[:limit],total=total,next_after=str(rows[limit-1]['id']) if len(rows)>limit else None)

    def credential(self, app_id, user_id):
        """Private sender boundary; a managed record always overrides legacy files."""
        with self.store.connection() as db:
            row=db.execute('SELECT a.*,u.enabled AS user_enabled FROM w2f_applications a JOIN w2f_users u ON u.id=a.user_id WHERE app_id=%s',
                           (app_id,)).fetchone()
        if row is None:
            return None
        if str(row['user_id'])!=str(user_id) or not row['enabled'] or row['removed'] or not row['user_enabled']:
            raise DeliveryError('app_credentials_unavailable','failed')
        try:
            return dict(user_id=str(row['user_id']),app_secret=self.cipher.decrypt(row['secret_cipher'].encode()).decode())
        except (InvalidToken,AttributeError,UnicodeError):
            raise DeliveryError('app_credentials_unavailable','failed') from None

    def check(self, user_id, application_id, actor):
        application=self.get(user_id,application_id)
        if not application['enabled'] or application['removed']:
            raise StoreError('application_unavailable',409)
        transport=Feishu(self.store.settings.environment,'/run/secrets/feishu_apps',
                         os.environ.get('W2F_FEISHU_BASE_URL','https://open.feishu.cn'),credentials_provider=self.credential)
        checks=dict(authentication='not_checked',bot='not_checked',application_status='not_checked',
                    chat_list='not_checked',target_delivery='not_checked')
        try:
            token=transport.token(application['app_id'],user_id)
            checks['authentication']='passed'
            checks.update(transport.probe(token))
        except DeliveryError as error:
            checks['authentication']='rejected' if error.outcome=='failed' else 'unavailable'
        with self.store.connection(write=True) as db:
            current=self._row(db,user_id,application_id)
            if current['revision']!=application['revision'] or current['enabled']!=application['enabled'] or current['removed']:
                raise StoreError('application_changed',409)
            db.execute('UPDATE w2f_applications SET checks=%s,checked_at=clock_timestamp() WHERE id=%s',
                       (Jsonb(checks),application_id))
            audit(db,user_id,actor,'application_checked',application_id,'检查认证、机器人及群检索权限')
            return self._row(db,user_id,application_id)
