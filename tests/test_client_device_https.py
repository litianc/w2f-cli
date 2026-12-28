"""Portable client proof. Real CLI, reader and TLS, synthetic tenant API."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from client.device_state import atomic_write, locked, read_private
from tests.client_fixture import make_reader


READER = """
import json, os, sys
if sys.argv[1] == "pairing-context":
    data = dict(account="synthetic-account", groups=["fixture@chatroom"])
else:
    assert sys.argv[1] == "sync-page"
    assert sys.argv[sys.argv.index("--talker") + 1] == "fixture@chatroom"
    base = int(sys.argv[sys.argv.index("--after-local-id") + 1])
    high = int(os.environ["FIXTURE_HIGH"])
    rows = [dict(local_id=i, create_time=i, server_id=str(i+10), talker="fixture@chatroom",
                 local_type=1, kind_name="text", text="synthetic-%d" % i)
            for i in range(base+1, high+1)]
    data = dict(contract="ordered_sync_v1", through_local_id=high, messages=rows, has_more=False)
print(json.dumps(dict(ok=True, data=data)))
"""


def tls(root):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'fixture')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    atomic_write(root / 'cert.pem', cert.public_bytes(serialization.Encoding.PEM))
    atomic_write(root / 'key.pem', key.private_bytes(serialization.Encoding.PEM,
                 serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(root / 'cert.pem', root / 'key.pem')
    return ctx


class Tenant(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path != '/health/ready' or self.headers.get('Authorization'):
            return self.send_error(403)
        self.send_response(200)
        self.send_header('X-W2F-Relay', self.server.protocol)
        self.end_headers()
        self.wfile.write(json.dumps(dict(status="ok", api="/api/v05", protocol=self.server.protocol)).encode())

    def do_POST(self):
        api = self.server
        api.paths.append(self.path)
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        body = api.device
        if self.path == '/api/v05/pair':
            if data['pairing_id'] != body['pairing_id'] or data['code'] != '000042':
                return self.send_error(403)
            api.auth = self.headers['Authorization']
        if not api.auth or api.auth != self.headers['Authorization']:
            self.send_response(401)
            self.send_header('X-W2F-Relay', api.protocol)
            self.end_headers()
            return
        if self.path == '/api/v05/device/sources':
            source, = data['sources']
            binding = str(uuid.uuid4())
            body['bindings'] = [dict(binding_id=binding, stream_id=binding, source_ref=source,
                                     expires_at=body['expires_at'])]
        elif self.path == '/api/v05/device/relay/check':
            body = dict(state='ready')
        elif self.path == '/api/v05/device/relay/status':
            body = dict(data, state='absent', retryable=True, message_id=None)
        elif self.path == '/api/v05/device/relay':
            api.inbox.append(data.pop('text'))
            body = dict(data, state='delivered', retryable=False, message_id='om_fixture')
        elif self.path not in ('/api/v05/pair', '/api/v05/device/status', '/api/v05/device/relay/snapshot'):
            return self.send_error(404)
        self.send_response(200)
        self.send_header('X-W2F-Relay', api.protocol)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    do_PUT = do_POST


class PortableRelay(unittest.TestCase):
    def test_missing_fcntl_real_pair_sources_status_relay_and_cleanup(self):
        self.exercise("")

    def test_win32_selection_with_host_file_protection(self):
        # Only dispatch is simulated outside Windows. os.name and the
        # actual file and lock APIs always remain those of the host.
        self.exercise("import client.mac_service; sys.platform='win32'; ")

    def exercise(self, selection):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        inputs, state = root / 'inputs', root / 'state'
        reader, env = make_reader(root, READER, FIXTURE_HIGH='1')
        pairing_id = str(uuid.uuid4())
        with locked(inputs, create=True):
            ctx = tls(inputs)
            atomic_write(inputs / 'ticket', json.dumps(dict(pairing_id=pairing_id, code='000042')).encode())
            atomic_write(inputs / 'consent', b'["fixture@chatroom"]')
        api = HTTPServer(('127.0.0.1', 0), Tenant)
        self.addCleanup(api.server_close)
        api.socket = ctx.wrap_socket(api.socket, server_side=True)
        api.protocol = 'relay-v1/snapshot-check-v1'
        api.device = dict(pairing_id=pairing_id, device_id=str(uuid.uuid4()), bindings=[],
                          expires_at=(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat())
        api.auth, api.inbox, api.paths = None, [], []
        worker = threading.Thread(target=api.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(api.shutdown)

        def cli(*args, rc=0):
            # Only the POSIX Python module is absent. Native Windows must use
            # real NTFS security and kernel locks; never patch os.name.
            program = ("import runpy,sys; sys.modules['fcntl']=None; " + selection +
                       "runpy.run_module('client',run_name='__main__',alter_sys=True)")
            p = subprocess.run([sys.executable, '-c', program, '--state-dir', state, *args],
                               capture_output=True, text=True, encoding='utf-8', timeout=20, env=env)
            self.assertEqual(p.returncode, rc, p.stderr)
            self.assertNotIn('Traceback', p.stderr)
            return json.loads(p.stdout)

        args = ('pair', '--reader', reader, '--url', f'https://127.0.0.1:{api.server_port}',
                '--ca-file', inputs / 'cert.pem', '--code-file', inputs / 'ticket')
        api.protocol = 'legacy'
        self.assertEqual(cli(*args, rc=1)['error']['code'], 'protocol_mismatch')
        self.assertEqual(api.paths, ['/health/ready'])
        self.assertEqual(list(state.iterdir()), [])
        api.protocol = 'relay-v1/snapshot-check-v1'
        self.assertEqual(cli(*args)['device_id'], api.device['device_id'])
        (inputs / 'ticket').unlink()
        self.assertEqual(cli(*args)['device_id'], api.device['device_id'])
        self.assertEqual(api.paths.count('/api/v05/pair'), 1)
        self.assertEqual(len(cli('pair-sources', '--consent-file', inputs / 'consent')['sources']), 1)
        self.assertEqual(cli('pair-status')['bindings'], api.device['bindings'])
        self.assertEqual(cli('relay')['initialized'], 1)
        env['FIXTURE_HIGH'] = '2'
        api.protocol = 'legacy'
        self.assertEqual(cli('relay', rc=1)['error']['code'], 'protocol_mismatch')
        self.assertFalse(api.inbox)
        api.protocol = 'relay-v1/snapshot-check-v1'
        self.assertEqual(cli('relay', '--interval', '1', '--rounds', '1')['delivered'], 1)
        self.assertEqual(cli('relay')['pending'], 0)
        self.assertEqual(api.inbox, ['synthetic-2'])
        before = list(api.paths)
        self.assertEqual(cli('relay', '--cleanup-only')['pending'], 0)
        self.assertEqual(api.paths, before)
        for name in ('pairing.json', 'device.key', 'relay.sqlite3'):
            raw = read_private(state / name)
            self.assertNotIn(api.auth.split()[1].encode(), raw)
            self.assertNotIn(b'synthetic-2', raw)
