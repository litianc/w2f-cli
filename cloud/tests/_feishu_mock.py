"""Local in-process HTTP mock for Feishu OpenAPI (auth, bot, directory, chats, members, messages)."""
from __future__ import annotations

from email.parser import BytesParser
from email.policy import default as email_default
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import urllib.parse
import uuid


class FeishuMockServer:
    """Thread-safe local HTTP Feishu fixture running on 127.0.0.1:<ephemeral>."""

    def __init__(self):
        self._lock = threading.Lock()
        self.apps: dict[str, str] = {}
        self.app_modes: dict[str, str] = {}
        self.chat_modes: dict[str, str] = {}
        self.probe_modes = {}
        self.retry_after = "1"
        self.fail_once_modes: dict[str, str] = {}
        self.departments: dict[str, dict[str, dict]] = {}
        self.scopes: dict[str, dict] = {}
        self.users: dict[str, dict[str, dict]] = {}
        self.user_modes: dict[tuple[str, str], str] = {}
        self.chats: dict[str, dict[str, dict]] = {}
        self.invalid_open_ids: set[str] = set()
        self.requests: list[dict] = []
        self.sent_messages: list[dict] = []
        self.uploaded_images: dict[str, dict] = {}
        self.uploaded_files: dict[str, dict] = {}
        self.receipts: dict[tuple[str, str], str] = {}
        self.created_seq = 0
        self.msg_seq = 0
        self.accepted = threading.Event()
        self.release = threading.Event()
        self.image_seq = 0
        self.file_seq = 0

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Retry-After', outer.retry_after)
                self.end_headers()
                self.wfile.write(raw)

            def _auth_app(self):
                auth = self.headers.get('Authorization', '')
                if not auth.startswith('Bearer mock-token-'):
                    return None
                app_id = auth.removeprefix('Bearer mock-token-')
                with outer._lock:
                    return app_id if app_id in outer.apps else None

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                query = urllib.parse.parse_qs(parsed.query)

                if path == '/open-apis/bot/v3/info':
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                    if mode == 'no_bot':
                        self.reply(400, dict(code=232025, msg='bot not enabled'))
                        return
                    bot = dict(activate_status=1 if mode == 'bot_inactive' else 2, app_name='MockBot')
                    if mode != 'bot_missing_id':
                        bot['open_id'] = 'ou_verify_bot'
                    self.reply(200, dict(code=0, bot=bot))
                    return

                if path == '/open-apis/contact/v3/users/find_by_department':
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                        dept = (query.get('department_id') or ['0'])[0]
                        dept_map = outer.departments.get(app_id, {})
                        entry = dept_map.get(dept, dict(users=[], children=[]))
                        users = list(entry.get('users', []))
                    if mode == 'permission_dir':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Access denied. Need scope contact:contact.base:readonly raw_secret={secret}',
                            error=dict(permission_violations=[dict(subject='contact:contact.base:readonly')]),
                        ))
                        return
                    if mode in {'dept_40004', 'dept_40004_scopes_denied', 'dept_40004_user_denied'} and dept == '0':
                        self.reply(400, dict(
                            code=40004,
                            msg=f'no dept authority error secret={secret}',
                        ))
                        return
                    if mode in {'dept_40004', 'dept_40004_scopes_denied', 'dept_40004_user_denied'} and dept not in dept_map:
                        self.reply(400, dict(
                            code=40004,
                            msg=f'no dept authority error secret={secret}',
                        ))
                        return
                    page_size = int((query.get('page_size') or ['50'])[0])
                    offset = int((query.get('page_token') or ['0'])[0])
                    page = users[offset:offset + page_size]
                    has_more = offset + page_size < len(users)
                    self.reply(200, dict(
                        code=0,
                        data=dict(
                            items=page,
                            has_more=has_more,
                            page_token=str(offset + page_size) if has_more else '',
                        ),
                    ))
                    return

                if path.startswith('/open-apis/contact/v3/departments/') and path.endswith('/children'):
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    dept = urllib.parse.unquote(path.removeprefix('/open-apis/contact/v3/departments/').removesuffix('/children'))
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        entry = outer.departments.get(app_id, {}).get(dept, dict(children=[]))
                        children = [dict(open_department_id=cid, name='Dept-' + cid) for cid in entry.get('children', [])]
                    self.reply(200, dict(code=0, data=dict(items=children, has_more=False)))
                    return

                if path == '/open-apis/contact/v3/scopes':
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                        scope_data = dict(outer.scopes.get(app_id, {}))
                    if mode == 'dept_40004_scopes_denied':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Access denied. Need contact:contact.base:readonly secret={secret}',
                            error=dict(permission_violations=[dict(subject='contact:contact.base:readonly')]),
                        ))
                        return
                    user_ids = list(scope_data.get('user_ids', []))
                    dept_ids = list(scope_data.get('department_ids', []))
                    page_size = int((query.get('page_size') or ['50'])[0])
                    offset = int((query.get('page_token') or ['0'])[0])
                    page_users = user_ids[offset:offset + page_size]
                    has_more = offset + page_size < len(user_ids)
                    self.reply(200, dict(
                        code=0,
                        data=dict(
                            user_ids=page_users,
                            department_ids=dept_ids if offset == 0 else [],
                            has_more=has_more,
                            page_token=str(offset + page_size) if has_more else '',
                        ),
                    ))
                    return

                if path.startswith('/open-apis/contact/v3/users/'):
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    open_id = urllib.parse.unquote(path.removeprefix('/open-apis/contact/v3/users/'))
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                        user_mode = outer.user_modes.get((app_id, open_id), 'success')
                        secret = outer.apps.get(app_id, '')
                        user = outer.users.get(app_id, {}).get(open_id)
                        if user is None:
                            for dept_entry in outer.departments.get(app_id, {}).values():
                                user = next((u for u in dept_entry.get('users', []) if u.get('open_id') == open_id), None)
                                if user is not None:
                                    break
                    if mode == 'dept_40004_user_denied' or user_mode == 'permission_denied':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Missing contact:user.base:readonly secret={secret}',
                            error=dict(permission_violations=[dict(subject='contact:user.base:readonly')]),
                        ))
                        return
                    if not user:
                        self.reply(400, dict(code=40003, msg=f'no user authority error secret={secret}'))
                        return
                    self.reply(200, dict(code=0, data=dict(user=user)))
                    return

                if path == '/open-apis/im/v1/chats':
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                        items = [
                            dict(
                                chat_id=c['chat_id'],
                                name=c['name'],
                                description=c.get('description', ''),
                                owner_id=c.get('owner_id', ''),
                                external=bool(c.get('external', False)),
                                chat_status=c.get('chat_status', 'normal'),
                            )
                            for c in outer.chats.get(app_id, {}).values()
                            if c.get('bot_in_chat', True)
                        ]
                    if mode == 'permission_chats':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Missing scope im:chat:readonly leak={secret}',
                            error=dict(permission_violations=[dict(subject='im:chat:readonly')]),
                        ))
                        return
                    page_size = int((query.get('page_size') or ['20'])[0])
                    offset = int((query.get('page_token') or ['0'])[0])
                    page = items[offset:offset + page_size]
                    has_more = offset + page_size < len(items)
                    self.reply(200, dict(
                        code=0,
                        data=dict(items=page, has_more=has_more, page_token=str(offset + page_size) if has_more else ''),
                    ))
                    return

                if path.startswith('/open-apis/im/v1/chats/') and path.endswith('/members/is_in_chat'):
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    chat_id = urllib.parse.unquote(
                        path.removeprefix('/open-apis/im/v1/chats/').removesuffix('/members/is_in_chat')
                    )
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        chat = outer.chats.get(app_id, {}).get(chat_id)
                        in_chat = bool(chat and chat.get('bot_in_chat', True))
                    if not chat:
                        self.reply(404, dict(code=232001, msg='chat not found'))
                        return
                    self.reply(200, dict(code=0, data=dict(is_in_chat=in_chat)))
                    return

                if path.startswith('/open-apis/im/v1/chats/'):
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    chat_id = urllib.parse.unquote(path.removeprefix('/open-apis/im/v1/chats/'))
                    with outer._lock:
                        outer.requests.append(dict(method='GET', path=self.path, app_id=app_id, body=None))
                        mode = outer.app_modes.get(app_id, 'success')
                        chat = outer.chats.get(app_id, {}).get(chat_id)
                    fault = outer.probe_modes.get(chat_id)
                    if fault:
                        outer.accepted.set()
                        if fault == "slow":
                            outer.release.wait(8)
                        elif fault == "disconnect":
                            self.close_connection = True
                            return
                        else:
                            self.reply(503, dict(code=500))
                            return
                    if mode == 'permission_chats':
                        self.reply(400, dict(code=99991672, msg='missing im:chat:readonly'))
                        return
                    if not chat:
                        self.reply(404, dict(code=232001, msg='chat not found'))
                        return
                    self.reply(200, dict(
                        code=0,
                        data=dict(
                            chat_id=chat['chat_id'],
                            chat_mode=chat.get('chat_mode', 'group'),
                            external=chat.get('external', False),
                            name=chat['name'],
                            description=chat.get('description', ''),
                            owner_id=chat.get('owner_id', ''),
                            chat_status=chat.get('chat_status', 'normal'),
                        ),
                    ))
                    return

                if path.startswith('/open-apis/im/v1/messages/'):
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    msg_id = path.removeprefix('/open-apis/im/v1/messages/')
                    with outer._lock:
                        row = next((m for m in outer.sent_messages if m['message_id'] == msg_id and m['app_id'] == app_id), None)
                    if not row:
                        self.reply(404, dict(code=230001, msg='not found'))
                        return
                    self.reply(200, dict(
                        code=0,
                        data=dict(items=[dict(
                            message_id=row['message_id'],
                            chat_id=row['receive_id'],
                            parent_id=row.get('parent_message_id', ''),
                            sender=dict(id=app_id, id_type='app_id', sender_type='app'),
                            msg_type=row.get('msg_type', 'text'),
                            deleted=False,
                            body=dict(content=row['content']),
                        )]),
                    ))
                    return

                self.reply(404, dict(code=404, msg='unknown route'))

            def _parse_multipart(self, content_type: str, raw_body: bytes):
                msg = BytesParser(policy=email_default).parsebytes(
                    f'Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n'.encode('latin-1') + raw_body
                )
                fields = {}
                files = {}
                for part in msg.iter_parts():
                    name = part.get_param('name', header='Content-Disposition')
                    filename = part.get_filename()
                    payload = part.get_payload(decode=True) or b''
                    if filename is not None:
                        files[name] = dict(filename=filename, content_type=part.get_content_type(), data=payload)
                    elif name:
                        fields[name] = payload.decode('utf-8', errors='replace')
                return fields, files

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get('Content-Length') or '0')
                raw_body = self.rfile.read(length) if length else b'{}'
                content_type = self.headers.get('Content-Type', '')

                if path in {'/open-apis/im/v1/images', '/open-apis/im/v1/files'}:
                    app_id = self._auth_app()
                    if not app_id:
                        self.reply(401, dict(code=99991671, msg='invalid token'))
                        return
                    if not content_type.lower().startswith('multipart/form-data'):
                        self.reply(400, dict(code=400, msg='multipart required'))
                        return
                    fields, files = self._parse_multipart(content_type, raw_body)
                    with outer._lock:
                        outer.requests.append(dict(
                            method='POST', path=self.path, app_id=app_id,
                            body=dict(fields=fields, files={k: dict(filename=v['filename'], byte_size=len(v['data'])) for k, v in files.items()}),
                        ))
                        mode = outer.fail_once_modes.pop(f'{app_id}:{path}', None) or outer.app_modes.get(app_id, 'success')
                    if mode == 'hold_upload':
                        outer.accepted.set()
                        outer.release.wait(12)
                    if mode in {'media_rate', 'rate'}:
                        self.reply(429, dict(code=230020, msg='rate limited'))
                        return
                    if mode in {'media_503', '503'}:
                        self.reply(503, dict(code=500, msg='upload unavailable'))
                        return
                    if mode in {'media_reject', 'reject'}:
                        self.reply(400, dict(code=234001, msg='invalid media'))
                        return
                    if mode == 'permission_media':
                        self.reply(400, dict(
                            code=99991672, msg='missing im:resource',
                            error=dict(permission_violations=[dict(subject='im:resource')]),
                        ))
                        return

                    if path == '/open-apis/im/v1/images':
                        if fields.get('image_type') != 'message' or 'image' not in files:
                            self.reply(400, dict(code=234001, msg='image_type=message and image required'))
                            return
                        f = files['image']
                        with outer._lock:
                            outer.image_seq += 1
                            image_key = f'img_verify_{outer.image_seq}'
                            outer.uploaded_images[image_key] = dict(
                                image_key=image_key,
                                app_id=app_id,
                                image_type=fields['image_type'],
                                filename=f['filename'],
                                content_type=f['content_type'],
                                data=f['data'],
                                byte_size=len(f['data']),
                                sha256=hashlib.sha256(f['data']).hexdigest(),
                            )
                        self.reply(200, dict(code=0, data=dict(image_key=image_key)))
                        return

                    if not fields.get('file_type') or not fields.get('file_name') or 'file' not in files:
                        self.reply(400, dict(code=234001, msg='file_type, file_name, and file required'))
                        return
                    f = files['file']
                    with outer._lock:
                        outer.file_seq += 1
                        file_key = f'file_verify_{outer.file_seq}'
                        outer.uploaded_files[file_key] = dict(
                            file_key=file_key,
                            app_id=app_id,
                            file_type=fields['file_type'],
                            file_name=fields['file_name'],
                            filename=f['filename'],
                            content_type=f['content_type'],
                            data=f['data'],
                            byte_size=len(f['data']),
                            sha256=hashlib.sha256(f['data']).hexdigest(),
                        )
                    self.reply(200, dict(code=0, data=dict(file_key=file_key)))
                    return

                body = json.loads(raw_body.decode('utf-8'))

                if path == '/open-apis/auth/v3/tenant_access_token/internal':
                    app_id = body.get('app_id', '')
                    app_secret = body.get('app_secret', '')
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=dict(app_id=app_id)))
                        expected = outer.apps.get(app_id)
                        mode = outer.app_modes.get(app_id, 'success')
                    if mode == 'auth_rate':
                        self.reply(429, dict(code=99991400))
                        return
                    if expected != app_secret or mode == 'auth_rejected':
                        self.reply(400, dict(code=10003, msg='invalid credentials'))
                        return
                    if mode == 'auth_unavailable':
                        self.reply(503, dict(code=500, msg='auth unavailable'))
                        return
                    self.reply(200, dict(code=0, tenant_access_token='mock-token-' + app_id, expire=7200))
                    return

                app_id = self._auth_app()
                if not app_id:
                    self.reply(401, dict(code=99991671, msg='invalid token'))
                    return

                if path == '/open-apis/contact/v3/users/batch_get_id':
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                        mobiles = set(body.get('mobiles') or [])
                        emails = set(body.get('emails') or [])
                        matches = []
                        for dept_entry in outer.departments.get(app_id, {}).values():
                            for u in dept_entry.get('users', []):
                                if (u.get('mobile') and u['mobile'] in mobiles) or (u.get('email') and u['email'] in emails):
                                    matches.append(dict(
                                        user_id=u['open_id'],
                                        name=u.get('name', ''),
                                        en_name=u.get('en_name', ''),
                                        mobile=u.get('mobile', ''),
                                        email=u.get('email', ''),
                                        department_ids=u.get('department_ids', []),
                                    ))
                    if mode == 'permission_batch_id':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Missing contact:user.id:readonly secret={secret}',
                            error=dict(permission_violations=[dict(subject='contact:user.id:readonly')]),
                        ))
                        return
                    self.reply(200, dict(code=0, data=dict(user_list=matches)))
                    return

                if path == '/open-apis/im/v1/chats':
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                    if mode == 'permission_create':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Need im:chat im:chat:create leak={secret}',
                            error=dict(permission_violations=[dict(subject='im:chat'), dict(subject='im:chat:create')]),
                        ))
                        return
                    if mode == 'create_reject':
                        self.reply(400, dict(code=232011, msg='invalid chat params'))
                        return
                    if mode == 'create_503':
                        self.reply(503, dict(code=500, msg='upstream timeout'))
                        return
                    if mode == 'create_missing_id':
                        self.reply(200, dict(code=0, data={}))
                        return
                    if mode == 'create_drop':
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    with outer._lock:
                        outer.created_seq += 1
                        chat_id = f'oc_verify_created_{outer.created_seq}'
                        members = {uid for uid in (body.get('user_id_list') or []) if uid not in outer.invalid_open_ids}
                        if body.get('owner_id') and body['owner_id'] not in outer.invalid_open_ids:
                            members.add(body['owner_id'])
                        outer.chats.setdefault(app_id, {})[chat_id] = dict(
                            chat_id=chat_id,
                            name=body.get('name', ''),
                            description=body.get('description', ''),
                            owner_id=body.get('owner_id', ''),
                            members=members,
                            bot_in_chat=True,
                            external=False,
                            chat_status='normal',
                        )
                    self.reply(200, dict(code=0, data=dict(chat_id=chat_id, name=body.get('name', ''), owner_id=body.get('owner_id', ''))))
                    return

                if path.startswith('/open-apis/im/v1/chats/') and path.endswith('/members'):
                    chat_id = urllib.parse.unquote(path.removeprefix('/open-apis/im/v1/chats/').removesuffix('/members'))
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        mode = outer.app_modes.get(app_id, 'success')
                        secret = outer.apps.get(app_id, '')
                        chat = outer.chats.get(app_id, {}).get(chat_id)
                        invalid_ids = list(outer.invalid_open_ids)
                    if mode == 'permission_members':
                        self.reply(400, dict(
                            code=99991672,
                            msg=f'Need im:chat:members:write_only leak={secret}',
                            error=dict(permission_violations=[dict(subject='im:chat:members:write_only')]),
                        ))
                        return
                    if not chat:
                        self.reply(404, dict(code=232001, msg='chat not found'))
                        return
                    requested = list(body.get('id_list') or [])
                    invalid = [uid for uid in requested if uid in invalid_ids]
                    valid = [uid for uid in requested if uid not in invalid_ids]
                    with outer._lock:
                        chat.setdefault('members', set()).update(valid)
                    self.reply(200, dict(code=0, data=dict(invalid_id_list=invalid, not_existed_id_list=[])))
                    return

                if path.startswith('/open-apis/im/v1/messages/') and path.endswith('/reply'):
                    parent_id = urllib.parse.unquote(
                        path.removeprefix('/open-apis/im/v1/messages/').removesuffix('/reply')
                    )
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        parent = next(
                            (m for m in outer.sent_messages if m['message_id'] == parent_id and m['app_id'] == app_id),
                            None,
                        )
                        if not parent:
                            self.reply(404, dict(code=230001, msg='parent message not found'))
                            return
                        chat_id = parent['receive_id']
                        chat_mode = outer.fail_once_modes.pop(chat_id, None) or outer.chat_modes.get(chat_id, 'success')
                        if chat_mode == 'rate':
                            self.reply(429, dict(code=230020, msg='rate limited'))
                            return
                        if chat_mode == 'reject':
                            self.reply(400, dict(code=230002, msg='rejected'))
                            return
                        if chat_mode == 'server_error':
                            self.reply(503, dict(code=500, msg='upstream error'))
                            return
                        key = (app_id, body.get('uuid', ''))
                        msg_id = outer.receipts.get(key)
                        if not msg_id:
                            outer.msg_seq += 1
                            msg_id = f'om_verify_msg_{outer.msg_seq}'
                            outer.receipts[key] = msg_id
                            parsed_content = json.loads(body.get('content') or '{}')
                            outer.sent_messages.append(dict(
                                app_id=app_id,
                                receive_id=chat_id,
                                parent_message_id=parent_id,
                                msg_type=body.get('msg_type'),
                                content=body.get('content'),
                                parsed_content=parsed_content,
                                text=parsed_content.get('text', '') if isinstance(parsed_content, dict) else '',
                                image_key=parsed_content.get('image_key', '') if isinstance(parsed_content, dict) else '',
                                file_key=parsed_content.get('file_key', '') if isinstance(parsed_content, dict) else '',
                                uuid=body.get('uuid'),
                                message_id=msg_id,
                            ))
                    if chat_mode == 'hold_reply':
                        outer.accepted.set()
                        outer.release.wait(12)
                        self.close_connection = True
                        return
                    self.reply(200, dict(code=0, data=dict(message_id=msg_id)))
                    return

                if path == '/open-apis/im/v1/messages':
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        chat_id = body.get('receive_id', '')
                        chat_mode = outer.fail_once_modes.pop(chat_id, None) or outer.chat_modes.get(chat_id, 'success')
                        if chat_mode == 'rate':
                            self.reply(429, dict(code=230020, msg='rate limited'))
                            return
                        if chat_mode == 'reject':
                            self.reply(400, dict(code=230002, msg='rejected'))
                            return
                        if chat_mode == 'server_error':
                            self.reply(503, dict(code=500, msg='upstream error'))
                            return
                        key = (app_id, body.get('uuid', ''))
                        msg_id = outer.receipts.get(key)
                        if not msg_id:
                            outer.msg_seq += 1
                            msg_id = f'om_verify_msg_{outer.msg_seq}'
                            outer.receipts[key] = msg_id
                            parsed_content = json.loads(body.get('content') or '{}')
                            outer.sent_messages.append(dict(
                                app_id=app_id,
                                receive_id=chat_id,
                                parent_message_id='',
                                msg_type=body.get('msg_type'),
                                content=body.get('content'),
                                parsed_content=parsed_content,
                                text=parsed_content.get('text', '') if isinstance(parsed_content, dict) else '',
                                image_key=parsed_content.get('image_key', '') if isinstance(parsed_content, dict) else '',
                                file_key=parsed_content.get('file_key', '') if isinstance(parsed_content, dict) else '',
                                uuid=body.get('uuid'),
                                message_id=msg_id,
                            ))
                    if chat_mode == "slow":
                        outer.accepted.set()
                        outer.release.wait(8)
                    if chat_mode == "hold_receipt":
                        outer.accepted.set()
                        outer.release.wait(15)
                        self.close_connection = True
                        return
                    if chat_mode == "bad_receipt":
                        msg_id = "invalid"
                    self.reply(200, dict(code=0, data=dict(message_id=msg_id)))
                    return

                self.reply(404, dict(code=404, msg='unknown post route'))

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    def count_requests(self, method=None, path_prefix=None, app_id=None):
        with self._lock:
            return sum(
                1 for r in self.requests
                if (method is None or r['method'] == method)
                and (path_prefix is None or r['path'].startswith(path_prefix))
                and (app_id is None or r['app_id'] == app_id)
            )
