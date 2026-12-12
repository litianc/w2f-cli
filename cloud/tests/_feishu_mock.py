"""Local in-process HTTP mock for Feishu OpenAPI (auth, bot, directory, chats, members, messages)."""
from __future__ import annotations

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
        self.departments: dict[str, dict[str, dict]] = {}
        self.chats: dict[str, dict[str, dict]] = {}
        self.invalid_open_ids: set[str] = set()
        self.requests: list[dict] = []
        self.sent_messages: list[dict] = []
        self.receipts: dict[tuple[str, str], str] = {}
        self.created_seq = 0
        self.msg_seq = 0

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Retry-After', '1')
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
                    self.reply(200, dict(code=0, bot=dict(activate_status=2, app_name='MockBot', open_id='ou_verify_bot')))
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
                            sender=dict(id=app_id, id_type='app_id', sender_type='app'),
                            msg_type='text',
                            deleted=False,
                            body=dict(content=row['content']),
                        )]),
                    ))
                    return

                self.reply(404, dict(code=404, msg='unknown route'))

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get('Content-Length') or '0')
                raw_body = self.rfile.read(length) if length else b'{}'
                body = json.loads(raw_body.decode('utf-8'))

                if path == '/open-apis/auth/v3/tenant_access_token/internal':
                    app_id = body.get('app_id', '')
                    app_secret = body.get('app_secret', '')
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=dict(app_id=app_id)))
                        expected = outer.apps.get(app_id)
                        mode = outer.app_modes.get(app_id, 'success')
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

                if path == '/open-apis/im/v1/messages':
                    with outer._lock:
                        outer.requests.append(dict(method='POST', path=self.path, app_id=app_id, body=body))
                        chat_id = body.get('receive_id', '')
                        chat_mode = outer.chat_modes.get(chat_id, 'success')
                        if chat_mode == 'rate':
                            self.reply(429, dict(code=230020, msg='rate limited'))
                            return
                        if chat_mode == 'reject':
                            self.reply(400, dict(code=230002, msg='rejected'))
                            return
                        key = (app_id, body.get('uuid', ''))
                        msg_id = outer.receipts.get(key)
                        if not msg_id:
                            outer.msg_seq += 1
                            msg_id = f'om_verify_msg_{outer.msg_seq}'
                            outer.receipts[key] = msg_id
                            outer.sent_messages.append(dict(
                                app_id=app_id,
                                receive_id=chat_id,
                                msg_type=body.get('msg_type'),
                                content=body.get('content'),
                                text=(json.loads(body.get('content') or '{}')).get('text', ''),
                                uuid=body.get('uuid'),
                                message_id=msg_id,
                            ))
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
