"""Strict Feishu HTTP boundary. Unknown send outcomes are never reported as failures safe to replay."""
import http.client
import json
from pathlib import Path
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

PERMISSION_CODES = {99991672, 99991676, 99991679}
CONTACT_SCOPE_ERROR_CODES = {40003, 40004, 40014, 41050}
SCOPE_TOKEN_RE = re.compile(r'\b(?:im|contact|bot|bitable|drive|docx):[a-z0-9:._-]+\b')
_LOOPBACK_MOCK_RE = re.compile(r'http://127\.0\.0\.1:(\d{1,5})')
_OPEN_ID_RE = re.compile(r'ou_[A-Za-z0-9_-]{1,128}')
_CHAT_ID_RE = re.compile(r'oc_[A-Za-z0-9_]{1,128}')
_MSG_ID_RE = re.compile(r'om_[A-Za-z0-9_-]{1,128}')
_IMAGE_KEY_RE = re.compile(r'img_[A-Za-z0-9_-]{1,128}')
_FILE_KEY_RE = re.compile(r'file_[A-Za-z0-9_-]{1,128}')


def feishu_file_type(filename: str) -> str:
    ext = Path(str(filename or '')).suffix.lower()
    if ext == '.opus':
        return 'opus'
    if ext == '.mp4':
        return 'mp4'
    if ext == '.pdf':
        return 'pdf'
    if ext in {'.doc', '.docx'}:
        return 'doc'
    if ext in {'.xls', '.xlsx'}:
        return 'xls'
    if ext in {'.ppt', '.pptx'}:
        return 'ppt'
    return 'stream'


def _safe_header_token(value: str, fallback: str = 'file.bin') -> str:
    cleaned = re.sub(r'[\r\n"\x00]', '_', str(value or '')).strip()
    return cleaned or fallback


def _encode_multipart(fields, files):
    boundary = f'----W2FBoundary{uuid.uuid4().hex}'
    parts = []
    for name, value in fields:
        safe_name = _safe_header_token(name, 'field')
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{safe_name}"\r\n\r\n{value}\r\n'.encode('utf-8')
        )
    for field_name, filename, content_type, data in files:
        safe_field = _safe_header_token(field_name, 'file')
        safe_file = _safe_header_token(Path(str(filename or '')).name, 'attachment.bin')
        safe_ctype = _safe_header_token(content_type or 'application/octet-stream', 'application/octet-stream')
        header = (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_file}"\r\n'
            f'Content-Type: {safe_ctype}\r\n\r\n'
        ).encode('utf-8')
        parts.append(header)
        parts.append(data)
        parts.append(b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode('utf-8'))
    return boundary, b''.join(parts)


def extract_missing_scopes(body, defaults=()):
    """Extract only validated Feishu scope tokens; never echo untrusted raw messages."""
    found = []
    if isinstance(body, dict):
        err = body.get('error')
        if isinstance(err, dict):
            for item in (err.get('permission_violations') or ()):
                cand = item.get('subject') if isinstance(item, dict) else item
                if isinstance(cand, str):
                    for tok in SCOPE_TOKEN_RE.findall(cand):
                        if tok not in found:
                            found.append(tok)
        msg = body.get('msg')
        if isinstance(msg, str):
            for tok in SCOPE_TOKEN_RE.findall(msg):
                if tok not in found:
                    found.append(tok)
    if not found:
        for tok in defaults:
            if tok not in found:
                found.append(tok)
    return found


def mask_mobile(value):
    if not isinstance(value, str):
        return ''
    cleaned = value.strip()
    if not cleaned:
        return ''
    if len(cleaned) <= 4:
        return '****'
    if len(cleaned) <= 7:
        return cleaned[:2] + '***' + cleaned[-2:]
    return cleaned[:3] + '****' + cleaned[-4:]


def mask_email(value):
    if not isinstance(value, str):
        return ''
    cleaned = value.strip()
    local, sep, domain = cleaned.partition('@')
    if not sep:
        return ''
    prefix = local[:1] if local else ''
    return f'{prefix}***@{domain}'


class DeliveryError(Exception):
    def __init__(self, code, outcome='retry', retry_after=5, missing_scopes=(), feishu_code=None, detail=''):
        super().__init__(code)
        self.code, self.outcome, self.retry_after = code, outcome, retry_after
        self.missing_scopes = tuple(missing_scopes)
        self.feishu_code = feishu_code
        self.detail = detail


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Feishu:
    def __init__(self, environment, credentials_file, base_url='https://open.feishu.cn', clock=time.time, credentials_provider=None):
        loopback = _LOOPBACK_MOCK_RE.fullmatch(base_url)
        allowed_loopback = (environment in {'v040-ci', 'v050-ci'} and loopback is not None
                            and 1024 <= int(loopback.group(1)) <= 65535)
        if base_url != 'https://open.feishu.cn' and not (environment == 'v040-ci' and base_url == 'http://feishu-mock:8080') and not allowed_loopback:
            raise ValueError('Only official Feishu or the isolated CI fixture is supported')
        if environment == 'v050-ci' and not allowed_loopback:
            raise ValueError('Tenant CI requires an isolated loopback fixture')
        tenant_mode = environment in {'v050-selfhost', 'v050-ci'}
        self.tenant_mode = tenant_mode
        self.credentials_file = None if tenant_mode or credentials_file is None else Path(credentials_file)
        self.base_url, self.clock = base_url, clock
        self.mock = base_url.startswith('http:')
        self.cache = {}
        self.credentials_provider = credentials_provider
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def token(self, app_id, user_id):
        try:
            entry = self.credentials_provider(app_id,user_id) if self.credentials_provider else None
            if entry is None:
                if self.credentials_file is None:
                    raise ValueError()
                entries = json.loads(self.credentials_file.read_text(encoding='utf-8'))
                entry = entries[app_id]
            secret = entry['app_secret']
            if str(entry['user_id']) != str(user_id) or not isinstance(secret,str) or len(secret) < 12:
                raise ValueError()
            if self.mock and (not app_id.startswith('cli_verify_') or not secret.startswith('synthetic-')):
                raise ValueError()
        except (OSError,ValueError,KeyError,TypeError):
            raise DeliveryError('app_credentials_unavailable','failed') from None
        # Credential ownership is revalidated even on cache hits; no cross-user token reuse.
        cache_key = (str(user_id), app_id, secret)
        cached = self.cache.get(cache_key)
        if cached and self.clock() < cached[1]:
            return cached[0]
        status, body, headers = self._request('/open-apis/auth/v3/tenant_access_token/internal',
                                            dict(app_id=app_id,app_secret=secret), send=False)
        if status != 200 or type(body.get('code')) is not int or body['code'] != 0:
            raise DeliveryError('app_auth_rejected','retry' if status >= 500 or status == 429 else 'failed')
        token, expire = body.get('tenant_access_token'), body.get('expire')
        if not isinstance(token,str) or not token or type(expire) is not int or expire <= 0:
            raise DeliveryError('invalid_auth_response')
        self.cache[cache_key] = (token,self.clock()+max(0,expire-60))
        return token

    def probe(self, token):
        """Two bounded read-only probes; never imply target sending authorization."""
        def read(path):
            try:
                status,body,_=self._request(path,None,token,send=False)
                code=body.get('code')
                if status==200 and type(code) is int and code==0:
                    return 'passed',body
                if type(code) is int and code in {99991672,99991676,99991679}:
                    return 'permission_denied',{}
                if code==232025:
                    return 'not_enabled',{}
                return ('unavailable' if status>=500 or status==429 else 'rejected'),{}
            except DeliveryError:
                return 'unavailable',{}
        bot,body=read('/open-apis/bot/v3/info')
        activation='not_checked'
        if bot=='passed':
            info=body.get('bot')
            if (not isinstance(info,dict) or type(info.get('activate_status')) is not int
                    or info['activate_status'] not in range(7)):
                bot='invalid_response'
            else:
                activation={0:'pending_install',1:'tenant_disabled',2:'passed',3:'pending_enable',
                            4:'pending_enable',5:'license_disabled',6:'license_disabled'}[info['activate_status']]
        chats='not_checked'
        if bot=='passed' and activation=='passed':
            chats,body=read('/open-apis/im/v1/chats?page_size=1')
            if chats=='passed':
                data=body.get('data')
                if (not isinstance(data,dict) or not isinstance(data.get('items'),list)
                        or len(data['items'])>1 or type(data.get('has_more')) is not bool):
                    chats='invalid_response'
                elif not data['items']:
                    chats='invalid_response' if data['has_more'] else 'empty'
        return dict(bot=bot,application_status=activation,chat_list=chats)

    def _request(self, path, payload, token=None, send=True):
        headers={'Content-Type':'application/json; charset=utf-8'}
        if token:
            headers['Authorization']='Bearer '+token
        request=urllib.request.Request(self.base_url+path,
            data=None if payload is None else json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode(),headers=headers)
        try:
            try:
                response=self.opener.open(request,timeout=10)
            except urllib.error.HTTPError as exc:
                response=exc
            with response:
                status, headers=response.code,response.headers
                if self.tenant_mode and status == 429:
                    # Even a non-JSON rejection carries a valid Retry-After.
                    try:
                        data = json.loads(response.read(65536))
                    except (ValueError, RecursionError, OSError, http.client.HTTPException):
                        data = {}
                    return status, data if isinstance(data, dict) else {}, headers
                raw=response.read(1024*1024+1)
            if len(raw)>1024*1024:
                raise ValueError()
            body=json.loads(raw)
            if not isinstance(body,dict):
                raise ValueError()
            return status,body,headers
        except (OSError,urllib.error.URLError,http.client.HTTPException,ValueError):
            raise DeliveryError('send_response_unknown' if send else 'auth_unavailable',
                                'unknown' if send else 'retry') from None

    def _request_multipart(self, path, fields, files, token, timeout=30):
        boundary, body_bytes = _encode_multipart(fields, files)
        headers = {
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Authorization': 'Bearer ' + token,
        }
        request = urllib.request.Request(self.base_url + path, data=body_bytes, headers=headers, method='POST')
        try:
            try:
                response = self.opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                status, resp_headers = response.code, response.headers
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError()
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            return status, body, resp_headers
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
            raise DeliveryError('media_upload_unavailable', 'retry') from None

    def _parse_upload_response(self, status, body, headers, key_name, key_pattern, default_scope):
        code = body.get('code')
        if 200 <= status < 300 and type(code) is int and code == 0:
            data = body.get('data')
            key = data.get(key_name) if isinstance(data, dict) else None
            if isinstance(key, str) and key_pattern.fullmatch(key):
                return key
            raise DeliveryError('media_upload_unavailable', 'retry')
        if status == 429 or (type(code) is int and code in {230020, 99991400}):
            try:
                delay = max(1, min(3600, int(headers.get('Retry-After', '5'))))
            except ValueError:
                delay = 5
            raise DeliveryError('rate_limited', 'retry', delay)
        if type(code) is int and code in PERMISSION_CODES:
            raise DeliveryError(
                'permission_denied', 'failed',
                missing_scopes=extract_missing_scopes(body, (default_scope,)),
                feishu_code=code,
            )
        if status >= 500 or status < 200 or 300 <= status < 400 or type(code) is not int:
            raise DeliveryError('media_upload_unavailable', 'retry')
        raise DeliveryError('media_upload_rejected', 'failed', feishu_code=code)

    def upload_image(self, token, image_bytes, filename='image.png', content_type='image/png'):
        """Upload an image to Feishu IM and return its image_key."""
        status, body, headers = self._request_multipart(
            '/open-apis/im/v1/images',
            fields=[('image_type', 'message')],
            files=[('image', filename, content_type, image_bytes)],
            token=token,
            timeout=30,
        )
        return self._parse_upload_response(status, body, headers, 'image_key', _IMAGE_KEY_RE, 'im:resource')

    def upload_file(self, token, file_bytes, filename, content_type='application/octet-stream', file_type=None):
        """Upload a file to Feishu IM and return its file_key."""
        ftype = file_type or feishu_file_type(filename)
        status, body, headers = self._request_multipart(
            '/open-apis/im/v1/files',
            fields=[('file_type', ftype), ('file_name', filename)],
            files=[('file', filename, content_type, file_bytes)],
            token=token,
            timeout=60,
        )
        return self._parse_upload_response(status, body, headers, 'file_key', _FILE_KEY_RE, 'im:resource')

    def send(self, payload, token):
        clean_payload = {k: v for k, v in payload.items() if not str(k).startswith('_')}
        reply_to = clean_payload.pop('reply_to_message_id', None)
        if reply_to is not None:
            if not isinstance(reply_to, str) or not _MSG_ID_RE.fullmatch(reply_to):
                raise DeliveryError('send_rejected', 'failed')
            path = f'/open-apis/im/v1/messages/{reply_to}/reply'
            body_payload = {k: clean_payload[k] for k in ('msg_type', 'content', 'uuid') if k in clean_payload}
        else:
            path = '/open-apis/im/v1/messages?receive_id_type=chat_id'
            body_payload = clean_payload
        status, body, headers = self._request(path, body_payload, token)
        code = body.get('code')
        if 200 <= status < 300 and type(code) is int and code == 0:
            message_id = (body.get('data') or {}).get('message_id') if isinstance(body.get('data'), dict) else None
            if isinstance(message_id, str) and _MSG_ID_RE.fullmatch(message_id):
                return message_id
            raise DeliveryError('send_receipt_missing', 'unknown')
        if status == 429 or (type(code) is int and code in {230020, 99991400}):
            try:
                delay = max(1, min(3600, int(headers.get('Retry-After', '5'))))
            except ValueError:
                delay = 5
            raise DeliveryError('rate_limited', 'retry', delay)
        definite_rejections = {230001, 230002, 230006, 230013, 230015, 230017, 230018, 230019, 230022, 230025, 230027, 230028, 230029, 230034, 230035, 230036, 230038, 230053, 230054, 230055, 230075, 232009}
        if status >= 500 or type(code) is not int or code not in definite_rejections or status < 200 or 300 <= status < 400:
            raise DeliveryError('send_response_unknown', 'unknown')
        # A structured API rejection establishes only this attempt was rejected.
        raise DeliveryError('send_rejected', 'failed')

    def verify_text(self, message_id, app_id, user_id, payload):
        """Read back a persisted receipt, checking the actual sender, target and text."""
        if not re.fullmatch(r'om_[A-Za-z0-9_-]{1,128}',message_id):
            raise DeliveryError('invalid_receipt','failed')
        status,body,_=self._request('/open-apis/im/v1/messages/'+message_id,None,
                                   self.token(app_id,user_id),send=False)
        try:
            if status != 200 or type(body['code']) is not int or body['code'] != 0:
                raise ValueError()
            items=body['data']['items']
            if not isinstance(items,list) or len(items)!=1:
                raise ValueError()
            row=items[0]
            expected=json.loads(payload['content'])
            observed=json.loads(row['body']['content'])
            if (row['message_id']!=message_id or row['chat_id']!=payload['receive_id']
                    or row['msg_type']!='text' or row['deleted'] is not False
                    or row['sender']['id_type']!='app_id' or row['sender']['sender_type']!='app'
                    or row['sender']['id']!=app_id or observed!=expected):
                raise ValueError()
        except (KeyError,ValueError,TypeError):
            raise DeliveryError('readback_mismatch_or_unavailable','failed') from None
        return dict(message_id=message_id,verified=True)

    @staticmethod
    def _directory_candidate(item, open_id, fallback_mobile='', fallback_email=''):
        return dict(
            open_id=open_id,
            name=str(item.get('name') or ''),
            en_name=str(item.get('en_name') or ''),
            nickname=str(item.get('nickname') or ''),
            department_ids=[str(d) for d in (item.get('department_ids') or [])],
            masked_mobile=mask_mobile(item.get('mobile') or fallback_mobile),
            masked_email=mask_email(item.get('email') or fallback_email),
        )

    @staticmethod
    def _filter_directory_candidates(seen_users, raw_emails, query, limit, truncated=False):
        q = query.strip().lower() if isinstance(query, str) else ''
        filtered = []
        for uid, cand in seen_users.items():
            if q:
                haystack = ' '.join((
                    cand['name'], cand['en_name'], cand['nickname'],
                    raw_emails.get(uid, ''), cand['open_id'],
                )).lower()
                if q not in haystack:
                    continue
            filtered.append(cand)
        filtered.sort(key=lambda c: (c['name'], c['open_id']))
        return filtered[:limit], (truncated or len(filtered) > limit)

    def _directory_search_via_scopes(self, token, query='', limit=50):
        """Fallback lookup via /contact/v3/scopes when root department query lacks authority (e.g. code=40004)."""
        max_scope_pages = 5
        max_scope_users = 50
        max_scope_depts = 10
        max_raw = 200
        scope_user_ids = []
        scope_dept_ids = []
        seen_users = {}
        raw_emails = {}
        collected_missing = []
        truncated = False

        def note_missing(body, defaults=()):
            for tok in extract_missing_scopes(body, defaults):
                if tok not in collected_missing:
                    collected_missing.append(tok)

        page_token = None
        for _ in range(max_scope_pages):
            params = {'user_id_type': 'open_id', 'department_id_type': 'open_department_id', 'page_size': '50'}
            if page_token:
                params['page_token'] = page_token
            path = '/open-apis/contact/v3/scopes?' + urllib.parse.urlencode(params)
            try:
                status, body, _ = self._request(path, None, token, send=False)
            except DeliveryError:
                truncated = True
                break
            code = body.get('code')
            if type(code) is int and (code in PERMISSION_CODES or code in CONTACT_SCOPE_ERROR_CODES):
                note_missing(body, ('contact:contact.base:readonly',))
                truncated = True
                break
            if status != 200 or type(code) is not int or code != 0:
                note_missing(body)
                truncated = True
                break
            data = body.get('data') or {}
            if not isinstance(data, dict):
                break
            for uid in (data.get('user_ids') or []):
                uid_str = str(uid or '')
                if _OPEN_ID_RE.fullmatch(uid_str) and uid_str not in scope_user_ids:
                    if len(scope_user_ids) >= max_scope_users:
                        truncated = True
                        break
                    scope_user_ids.append(uid_str)
            for did in (data.get('department_ids') or []):
                did_str = str(did or '').strip()
                if did_str and did_str != '0' and did_str not in scope_dept_ids:
                    if len(scope_dept_ids) >= max_scope_depts:
                        truncated = True
                        break
                    scope_dept_ids.append(did_str)
            if not data.get('has_more') or not data.get('page_token'):
                break
            page_token = str(data['page_token'])

        for dept in scope_dept_ids:
            if len(seen_users) >= max_raw:
                truncated = True
                break
            dept_page_token = None
            while len(seen_users) < max_raw:
                params = {'department_id': dept, 'user_id_type': 'open_id', 'page_size': '50'}
                if dept_page_token:
                    params['page_token'] = dept_page_token
                path = '/open-apis/contact/v3/users/find_by_department?' + urllib.parse.urlencode(params)
                try:
                    status, body, _ = self._request(path, None, token, send=False)
                except DeliveryError:
                    truncated = True
                    break
                code = body.get('code')
                if type(code) is int and (code in PERMISSION_CODES or code in CONTACT_SCOPE_ERROR_CODES):
                    note_missing(body)
                    truncated = True
                    break
                if status != 200 or type(code) is not int or code != 0:
                    note_missing(body)
                    truncated = True
                    break
                data = body.get('data') or {}
                items = data.get('items') or []
                if not isinstance(items, list):
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    uid = str(item.get('open_id') or '')
                    if not _OPEN_ID_RE.fullmatch(uid) or uid in seen_users:
                        continue
                    seen_users[uid] = self._directory_candidate(item, uid)
                    raw_emails[uid] = str(item.get('email') or '')
                    if len(seen_users) >= max_raw:
                        truncated = True
                        break
                if not data.get('has_more') or not data.get('page_token'):
                    break
                dept_page_token = str(data['page_token'])

        for uid in scope_user_ids:
            if uid in seen_users:
                continue
            if len(seen_users) >= max_raw:
                truncated = True
                break
            user_path = f'/open-apis/contact/v3/users/{urllib.parse.quote(uid, safe="")}?user_id_type=open_id'
            try:
                u_status, u_body, _ = self._request(user_path, None, token, send=False)
            except DeliveryError:
                truncated = True
                continue
            u_code = u_body.get('code')
            if u_status == 200 and type(u_code) is int and u_code == 0:
                user_obj = (u_body.get('data') or {}).get('user')
                if isinstance(user_obj, dict):
                    seen_users[uid] = self._directory_candidate(user_obj, uid)
                    raw_emails[uid] = str(user_obj.get('email') or '')
                continue
            if type(u_code) is int and (u_code in PERMISSION_CODES or u_code in CONTACT_SCOPE_ERROR_CODES):
                note_missing(u_body, ('contact:user.base:readonly',) if u_code in PERMISSION_CODES else ())
            else:
                note_missing(u_body)
            truncated = True

        candidates, is_truncated = self._filter_directory_candidates(seen_users, raw_emails, query, limit, truncated)
        if candidates:
            return dict(
                ok=True,
                permission_denied=False,
                missing_scopes=[],
                actionable_message='',
                candidates=candidates,
                truncated=is_truncated,
                manual_fallback_allowed=True,
                lookup_mode='app_scopes_fallback',
            )

        missing = list(dict.fromkeys([
            *collected_missing,
            'contact:user.base:readonly',
            'contact:contact.base:readonly',
        ]))
        return dict(
            ok=False,
            permission_denied=True,
            missing_scopes=missing,
            actionable_message=(
                '当前应用仅有部分通讯录可用范围，无根部门查询权限且未在可用范围内匹配到目标同事。'
                '请在飞书开放平台检查应用「可用范围」是否包含目标成员，并开通 '
                'contact:user.base:readonly 与 contact:contact.base:readonly 权限，'
                '或直接手工填写内部同事 open_id。'
            ),
            candidates=[],
            truncated=False,
            manual_fallback_allowed=True,
            lookup_mode='app_scopes_fallback',
        )

    def directory_search(self, token, query='', department_id='0', mobile=None, email=None, limit=50):
        """Search colleague candidates via the selected owned app's tenant_access_token."""
        limit = max(1, min(100, int(limit)))
        clean_mobile = mobile.strip() if isinstance(mobile, str) else ''
        clean_email = email.strip() if isinstance(email, str) else ''
        if clean_mobile or clean_email:
            payload = dict(include_resigned=False)
            if clean_mobile:
                payload['mobiles'] = [clean_mobile]
            if clean_email:
                payload['emails'] = [clean_email]
            status, body, _ = self._request(
                '/open-apis/contact/v3/users/batch_get_id?user_id_type=open_id',
                payload, token, send=False,
            )
            code = body.get('code')
            if type(code) is int and (code in PERMISSION_CODES or code in CONTACT_SCOPE_ERROR_CODES):
                return dict(
                    ok=False, permission_denied=True,
                    missing_scopes=extract_missing_scopes(body, ('contact:user.id:readonly',)),
                    actionable_message='当前应用缺少按手机号或邮箱匹配用户权限（或目标成员不在可用范围内），请补充权限或直接手工填写 open_id。',
                    candidates=[], truncated=False, manual_fallback_allowed=True,
                )
            if status != 200 or type(code) is not int or code != 0:
                raise DeliveryError(
                    'directory_lookup_failed',
                    'retry' if status >= 500 or status == 429 else 'failed',
                    feishu_code=code if isinstance(code, int) else None,
                )
            user_list = (body.get('data') or {}).get('user_list')
            if not isinstance(user_list, list):
                raise DeliveryError('invalid_directory_response', 'failed')
            candidates = []
            for item in user_list:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get('user_id') or item.get('open_id') or '')
                if not _OPEN_ID_RE.fullmatch(uid):
                    continue
                candidates.append(self._directory_candidate(item, uid, clean_mobile, clean_email))
            return dict(
                ok=True, permission_denied=False, missing_scopes=[], actionable_message='',
                candidates=candidates[:limit], truncated=len(candidates) > limit,
                manual_fallback_allowed=True,
            )

        root_dept = department_id.strip() if isinstance(department_id, str) and department_id.strip() else '0'
        queue = [root_dept]
        seen_depts = set()
        seen_users = {}
        raw_emails = {}
        truncated = False
        max_depts = 20
        max_raw = 200
        while queue and len(seen_depts) < max_depts and len(seen_users) < max_raw:
            dept = queue.pop(0)
            if dept in seen_depts:
                continue
            seen_depts.add(dept)
            page_token = None
            while len(seen_users) < max_raw:
                params = {'department_id': dept, 'user_id_type': 'open_id', 'page_size': '50'}
                if page_token:
                    params['page_token'] = page_token
                path = '/open-apis/contact/v3/users/find_by_department?' + urllib.parse.urlencode(params)
                status, body, _ = self._request(path, None, token, send=False)
                code = body.get('code')
                if type(code) is int and code in PERMISSION_CODES:
                    if len(seen_depts) == 1 and not seen_users:
                        return dict(
                            ok=False, permission_denied=True,
                            missing_scopes=extract_missing_scopes(body, ('contact:contact.base:readonly',)),
                            actionable_message='当前应用缺少通讯录读取权限，请在飞书开放平台补充权限，或直接手工填写内部同事 open_id。',
                            candidates=[], truncated=False, manual_fallback_allowed=True,
                        )
                    truncated = True
                    break
                if type(code) is int and code in CONTACT_SCOPE_ERROR_CODES:
                    if len(seen_depts) == 1 and not seen_users:
                        return self._directory_search_via_scopes(token, query=query, limit=limit)
                    truncated = True
                    break
                if status != 200 or type(code) is not int or code != 0:
                    raise DeliveryError(
                        'directory_lookup_failed',
                        'retry' if status >= 500 or status == 429 else 'failed',
                        feishu_code=code if isinstance(code, int) else None,
                    )
                data = body.get('data') or {}
                items = data.get('items')
                if items is None:
                    items = []
                if not isinstance(items, list):
                    raise DeliveryError('invalid_directory_response', 'failed')
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    uid = str(item.get('open_id') or '')
                    if not _OPEN_ID_RE.fullmatch(uid) or uid in seen_users:
                        continue
                    seen_users[uid] = self._directory_candidate(item, uid)
                    raw_emails[uid] = str(item.get('email') or '')
                    if len(seen_users) >= max_raw:
                        truncated = True
                        break
                if not data.get('has_more') or not data.get('page_token'):
                    break
                page_token = str(data['page_token'])
            if len(seen_depts) + len(queue) < max_depts and len(seen_users) < max_raw:
                child_path = (
                    '/open-apis/contact/v3/departments/'
                    + urllib.parse.quote(dept, safe='')
                    + '/children?'
                    + urllib.parse.urlencode({'department_id_type': 'open_department_id', 'page_size': '50'})
                )
                try:
                    c_status, c_body, _ = self._request(child_path, None, token, send=False)
                except DeliveryError:
                    c_status, c_body = 0, {}
                if c_status == 200 and type(c_body.get('code')) is int and c_body['code'] == 0:
                    for item in ((c_body.get('data') or {}).get('items') or []):
                        if isinstance(item, dict):
                            cid = str(item.get('open_department_id') or item.get('department_id') or '')
                            if cid and cid not in seen_depts and cid not in queue:
                                queue.append(cid)
                elif type(c_body.get('code')) is int and (
                    c_body['code'] in PERMISSION_CODES or c_body['code'] in CONTACT_SCOPE_ERROR_CODES
                ):
                    truncated = True
        if queue:
            truncated = True

        candidates, is_truncated = self._filter_directory_candidates(seen_users, raw_emails, query, limit, truncated)
        return dict(
            ok=True, permission_denied=False, missing_scopes=[], actionable_message='',
            candidates=candidates, truncated=is_truncated,
            manual_fallback_allowed=True,
        )

    def list_chats(self, token, query='', page_token=None, page_size=20):
        """List bot-visible Feishu groups using the selected owned application token."""
        page_size = max(1, min(100, int(page_size)))
        q = query.strip().lower() if isinstance(query, str) else ''

        def fetch_page(size, cursor=None):
            params = {'page_size': str(size)}
            if cursor:
                params['page_token'] = cursor
            path = '/open-apis/im/v1/chats?' + urllib.parse.urlencode(params)
            status, body, _ = self._request(path, None, token, send=False)
            code = body.get('code')
            if type(code) is int and code in PERMISSION_CODES:
                return None, dict(
                    ok=False, permission_denied=True,
                    missing_scopes=extract_missing_scopes(body, ('im:chat:readonly',)),
                    actionable_message='当前应用缺少群列表读取权限，请在飞书开放平台补充 im:chat:readonly 权限。',
                    items=[], has_more=False, page_token=None,
                )
            if status != 200 or type(code) is not int or code != 0:
                raise DeliveryError(
                    'chat_list_failed',
                    'retry' if status >= 500 or status == 429 else 'failed',
                    feishu_code=code if isinstance(code, int) else None,
                )
            data = body.get('data')
            if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                raise DeliveryError('invalid_chat_list_response', 'failed')
            items = []
            for row in data['items']:
                if not isinstance(row, dict):
                    continue
                cid = str(row.get('chat_id') or '')
                if not _CHAT_ID_RE.fullmatch(cid):
                    continue
                items.append(dict(
                    chat_id=cid,
                    name=str(row.get('name') or ''),
                    description=str(row.get('description') or ''),
                    owner_id=str(row.get('owner_id') or ''),
                    external=bool(row.get('external', False)),
                    chat_status=str(row.get('chat_status') or 'normal'),
                ))
            return dict(items=items, has_more=bool(data.get('has_more')), page_token=data.get('page_token')), None

        if not q:
            page, err = fetch_page(page_size, page_token)
            if err:
                return err
            return dict(
                ok=True, permission_denied=False, missing_scopes=[], actionable_message='',
                items=page['items'], has_more=page['has_more'], page_token=page['page_token'],
            )

        matched = []
        cursor = page_token
        more_pages = False
        for _ in range(5):
            page, err = fetch_page(50, cursor)
            if err:
                return err
            for item in page['items']:
                haystack = ' '.join((item['name'], item['chat_id'], item['description'])).lower()
                if q in haystack:
                    matched.append(item)
            more_pages = page['has_more'] and bool(page['page_token'])
            if not more_pages or len(matched) > page_size:
                break
            cursor = page['page_token']
        return dict(
            ok=True, permission_denied=False, missing_scopes=[], actionable_message='',
            items=matched[:page_size], has_more=more_pages or len(matched) > page_size, page_token=None,
        )

    def inspect_chat(self, token, chat_id):
        """Verify target chat details and that the selected app bot is inside the chat."""
        if not isinstance(chat_id, str) or not _CHAT_ID_RE.fullmatch(chat_id):
            raise DeliveryError('invalid_target', 'failed')
        status, body, _ = self._request('/open-apis/im/v1/chats/' + urllib.parse.quote(chat_id, safe=''),
                                        None, token, send=False)
        code = body.get('code')
        if type(code) is int and code in PERMISSION_CODES:
            return dict(
                ok=False, status='permission_denied', chat_id=chat_id, bot_in_chat=False,
                missing_scopes=extract_missing_scopes(body, ('im:chat:readonly',)),
                actionable_message='当前应用缺少群详情读取权限（im:chat:readonly）。',
            )
        if status == 404 or (type(code) is int and code in {230002, 232001, 232002}):
            return dict(
                ok=False, status='chat_not_found', chat_id=chat_id, bot_in_chat=False,
                missing_scopes=[], actionable_message='目标群不存在或机器人不可见。',
            )
        if status != 200 or type(code) is not int or code != 0:
            raise DeliveryError(
                'chat_inspect_failed',
                'retry' if status >= 500 or status == 429 else 'failed',
                feishu_code=code if isinstance(code, int) else None,
            )
        info = body.get('data') or {}
        if not isinstance(info, dict):
            info = {}

        in_status, in_body, _ = self._request(
            '/open-apis/im/v1/chats/' + urllib.parse.quote(chat_id, safe='') + '/members/is_in_chat',
            None, token, send=False,
        )
        in_code = in_body.get('code')
        if type(in_code) is int and in_code in PERMISSION_CODES:
            return dict(
                ok=False, status='permission_denied', chat_id=chat_id,
                name=str(info.get('name') or ''), bot_in_chat=False,
                missing_scopes=extract_missing_scopes(in_body, ('im:chat:readonly',)),
                actionable_message='当前应用缺少核验机器人入群状态的权限。',
            )
        if in_status != 200 or type(in_code) is not int or in_code != 0:
            raise DeliveryError(
                'chat_inspect_failed',
                'retry' if in_status >= 500 or in_status == 429 else 'failed',
                feishu_code=in_code if isinstance(in_code, int) else None,
            )
        is_in = bool((in_body.get('data') or {}).get('is_in_chat'))
        if not is_in:
            return dict(
                ok=False, status='bot_not_in_chat', chat_id=chat_id,
                name=str(info.get('name') or ''), owner_id=str(info.get('owner_id') or ''),
                bot_in_chat=False, missing_scopes=[],
                actionable_message='机器人尚未加入该飞书群，无法启用投递。',
            )
        return dict(
            ok=True, status='ready', chat_id=chat_id,
            name=str(info.get('name') or ''), description=str(info.get('description') or ''),
            owner_id=str(info.get('owner_id') or ''),
            chat_status=str(info.get('chat_status') or 'normal'),
            bot_in_chat=True, missing_scopes=[], actionable_message='',
        )

    def create_chat(self, token, name, member_open_ids=(), owner_open_id=None, description=''):
        """Create a Feishu group using the selected bot identity. Ambiguous failures raise outcome='unknown'."""
        payload = dict(name=name, chat_mode='group', chat_type='private')
        if description:
            payload['description'] = description
        if owner_open_id:
            if not _OPEN_ID_RE.fullmatch(owner_open_id):
                raise DeliveryError('invalid_owner_open_id', 'failed')
            payload['owner_id'] = owner_open_id
        if member_open_ids:
            for uid in member_open_ids:
                if not _OPEN_ID_RE.fullmatch(uid):
                    raise DeliveryError('invalid_member_open_id', 'failed')
            payload['user_id_list'] = list(member_open_ids)

        status, body, _ = self._request('/open-apis/im/v1/chats?user_id_type=open_id', payload, token, send=True)
        code = body.get('code')
        if 200 <= status < 300 and type(code) is int and code == 0:
            data = body.get('data')
            chat_id = data.get('chat_id') if isinstance(data, dict) else None
            if isinstance(chat_id, str) and _CHAT_ID_RE.fullmatch(chat_id):
                return dict(
                    chat_id=chat_id,
                    name=str(data.get('name') or name),
                    owner_id=str(data.get('owner_id') or owner_open_id or ''),
                )
            raise DeliveryError('create_receipt_missing', 'unknown')
        if type(code) is int and code in PERMISSION_CODES:
            raise DeliveryError(
                'permission_denied', 'failed',
                missing_scopes=extract_missing_scopes(body, ('im:chat', 'im:chat:create')),
                feishu_code=code,
            )
        definite_rejections = {
            99991663, 99991668, 99991671, 10003, 10014,
            232001, 232009, 232010, 232011, 232012, 232015,
            232020, 232023, 232025, 232026, 232040, 232041,
        }
        if status >= 500 or status == 429 or type(code) is not int or code not in definite_rejections or status < 200 or 300 <= status < 400:
            raise DeliveryError(
                'create_response_unknown', 'unknown',
                feishu_code=code if isinstance(code, int) else None,
            )
        raise DeliveryError('create_rejected', 'failed', feishu_code=code)

    def add_chat_members(self, token, chat_id, member_open_ids):
        """Pull internal members (by open_id) into a Feishu group in batches of up to 50."""
        if not isinstance(chat_id, str) or not _CHAT_ID_RE.fullmatch(chat_id):
            raise DeliveryError('invalid_target', 'failed')
        ids = list(dict.fromkeys(member_open_ids))
        for uid in ids:
            if not isinstance(uid, str) or not _OPEN_ID_RE.fullmatch(uid):
                raise DeliveryError('invalid_member_open_id', 'failed')
        if not ids:
            return dict(ok=True, status='not_requested', requested=[], invalid_id_list=[], not_existed_id_list=[])
        invalid_all = []
        not_existed_all = []
        path = '/open-apis/im/v1/chats/' + urllib.parse.quote(chat_id, safe='') + '/members?member_id_type=open_id'
        for idx in range(0, len(ids), 50):
            batch = ids[idx:idx + 50]
            status, body, _ = self._request(path, dict(id_list=batch), token, send=False)
            code = body.get('code')
            if type(code) is int and code in PERMISSION_CODES:
                raise DeliveryError(
                    'permission_denied', 'failed',
                    missing_scopes=extract_missing_scopes(body, ('im:chat:update', 'im:chat:members:write_only')),
                    feishu_code=code,
                )
            if status != 200 or type(code) is not int or code != 0:
                raise DeliveryError(
                    'add_members_failed',
                    'retry' if status >= 500 or status == 429 else 'failed',
                    feishu_code=code if isinstance(code, int) else None,
                )
            data = body.get('data') or {}
            invalid_all.extend(str(x) for x in (data.get('invalid_id_list') or []))
            not_existed_all.extend(str(x) for x in (data.get('not_existed_id_list') or []))
        partial = bool(invalid_all or not_existed_all)
        return dict(
            ok=not partial,
            status='partial' if partial else 'succeeded',
            requested=ids,
            invalid_id_list=invalid_all,
            not_existed_id_list=not_existed_all,
        )
