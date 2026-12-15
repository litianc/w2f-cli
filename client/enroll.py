"""One-time registration with a durable client-owned retry proof."""
import getpass
import os
from pathlib import Path
import secrets
import ssl
import sys
import uuid

from client import VERSION
from client.collector import CollectionError
from client.upload import Uploader, prepare_endpoint, private_json, private_write
from w2f_protocol.ingest import VERSION as PROTOCOL, encode, identifier


def save(path, value):
    temporary = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    private_write(temporary, encode(value))
    os.replace(temporary,path)
    if os.name != 'nt':
        fd = os.open(path.parent,os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def clear_proof(root):
    (root/'enrollment-credentials.json').unlink(missing_ok=True)
    (root/'enrollment-pending.json').unlink(missing_ok=True)


def enroll(collector, reader, account, probe_talker, url, ca_file, code_file=None):
    if not collector.path.exists():
        collector.initialize(reader,account)
    with collector.database() as db:
        config = dict(db.execute('SELECT key,value FROM metadata'))
    if config['reader'] != str(Path(reader).expanduser().resolve()) or config['source_account'] != account:
        raise CollectionError('enrollment_configuration', '接入参数与现有状态不符；保留原设备和数据')
    # Probe only: neither creates a stream nor persists/imports the returned row.
    collector.preflight(probe_talker)
    try:
        endpoint = prepare_endpoint(collector.root,url,ca_file)
    except (ValueError,ssl.SSLError,UnicodeError):
        raise CollectionError('cloud_configuration', '接入需要 HTTPS 和可信 CA') from None
    pending_path = collector.root/'enrollment-pending.json'
    result_path = collector.root/'enrollment-result.json'
    uploader = Uploader(collector)
    uploader.check_ready(endpoint)
    if result_path.exists():
        saved = private_json(result_path)
        transport = uploader._config()
        if any(transport[k] != endpoint[k] for k in endpoint):
            raise CollectionError('enrollment_configuration', '不能通过重新接入更换云端地址或信任')
        observed = uploader._request(transport,'/api/v1/enrollment')
        if observed['device_id'] != saved['device_id'] or observed['user_id'] != saved['user_id']:
            raise CollectionError('enrollment_conflict', '登记结果不匹配；保留原数据')
        clear_proof(collector.root)
        return observed
    with collector.database() as db:
        db.execute('BEGIN IMMEDIATE')
        if pending_path.exists():
            pending = private_json(pending_path)
            if pending['endpoint'] != endpoint:
                raise CollectionError('enrollment_configuration', '未确认的接入必须沿用原云端地址和信任')
        else:
            if (collector.root/'cloud.json').exists():
                raise CollectionError('already_connected', '现有设备已配置上传；不能重新登记或覆盖凭据')
            if code_file:
                supplied = private_json(code_file)
                if not isinstance(supplied,dict) or set(supplied) != {'code'}:
                    raise CollectionError('enrollment_code', '接入码文件只能包含 code 字段')
                code = supplied['code']
            else:
                code = getpass.getpass('一次性接入码：')
            if not isinstance(code,str) or not 32<=len(code)<=128:
                raise CollectionError('enrollment_code', '接入码格式无效')
            pending = dict(endpoint=endpoint,request=dict(code=code,device_id=config['device_id'],
                source_account=account,token=secrets.token_urlsafe(32),client_version=VERSION,platform=sys.platform))
            save(pending_path,pending)
    request = pending['request']
    if request['device_id'] != config['device_id'] or request['source_account'] != account:
        raise CollectionError('enrollment_configuration', '未确认的接入与本地设备不符')
    credentials = dict(protocol=PROTOCOL,device_id=config['device_id'],source_account=account,
                       auth_version=1,token=request['token'])
    transport = dict(**endpoint,credentials=credentials)
    # On a lost POST response, the locally persisted token proves ownership of
    # the previously created device. The code itself is not an upload credential.
    try:
        observed = uploader._request(transport,'/api/v1/enrollment')
    except CollectionError as error:
        if error.code != 'cloud_rejected':
            raise
        observed = uploader._request(transport,'/api/v1/enrollments',request)
    try:
        identifier(observed['user_id'])
        if (observed.get('enrolled') is not True or observed.get('protocol') != PROTOCOL
                or observed.get('auth_version') != 1
                or any(observed.get(k) != request[k] for k in ('device_id','source_account','client_version','platform'))):
            raise ValueError()
    except (ValueError,KeyError,TypeError):
        raise CollectionError('enrollment_response', '未取得匹配的完整登记结果；保留接入重试证明') from None
    credentials_file = collector.root/'enrollment-credentials.json'
    save(credentials_file,credentials)
    uploader.connect(credentials_file,url,ca_file)
    save(result_path,observed)
    # Persistent upload credentials now live in private cloud.json. Remove the
    # consumed code and redundant token file only after the confirmed result.
    clear_proof(collector.root)
    return observed
