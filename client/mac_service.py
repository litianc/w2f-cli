"""macOS LaunchAgent service, single-instance lock, resident loop, and sanitized diagnostics."""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from integrations import readerd_client as rpc
from integrations.kqueue_watch import PROFILES
from client import VERSION
from client.collector import CollectionError, Collector
from client.upload import NoRedirect, Uploader, private_json

SERVICE_LABEL_PREFIX = 'com.w2f.client'
PROFILE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$')
ATTENTION_ERROR_CODES = frozenset({
    'authorization_revoked',
    'authorization_mismatch',
    'user_disabled',
    'account_requires_handover',
    'recovery_required',
    'cloud_configuration',
    'state_format',
    'state_path',
})
SENSITIVE_KEYS = frozenset({
    'token',
    'secret',
    'password',
    'authorization',
    'code',
    'app_secret',
    'access_token',
    'refresh_token',
    'private_key',
    'payload',
    'text',
    'content',
    'messages',
    'raw_stdout',
    'raw_stderr',
})
SENSITIVE_SUFFIXES = ('_token', '_secret', '_password', '_key')
BEARER_RE = re.compile(r'(?i)\bBearer\s+\S+')
LAUNCHD_NOT_FOUND_RC = {3, 113}


class LockContentionError(CollectionError):
    """Raised when another resident collector already holds the instance lock."""

    def __init__(self, message, *, pid=None, started_at=None, lock_path=None):
        super().__init__('already_running', message)
        self.pid = pid
        self.started_at = started_at
        self.lock_path = str(lock_path) if lock_path is not None else None


def validate_profile(profile: str) -> str:
    """Validate and return a safe profile name for LaunchAgent labels and directories."""
    if not isinstance(profile, str) or not PROFILE_RE.match(profile):
        raise CollectionError('configuration', 'profile 只能包含字母、数字、点、下划线和连字符（1–48 位）')
    return profile


def service_label(profile: str) -> str:
    """Return the isolated user-level LaunchAgent label for the given profile."""
    return f'{SERVICE_LABEL_PREFIX}.{validate_profile(profile)}'


def default_state_dir(profile: str) -> Path:
    """Return the default isolated state directory for a Mac collector profile."""
    return Path.home() / 'Library' / 'Application Support' / 'w2f-v040-client' / 'profiles' / validate_profile(profile) / 'state'


def normalize_abs_no_symlink(path_like, *, code: str = 'state_path', reject_root: bool = False) -> Path:
    """Validate an absolute non-symlink path without destroying non-existent leaves."""
    raw = Path(path_like).expanduser()
    if not raw.is_absolute() or raw.is_symlink():
        raise CollectionError(code, f'必须使用非符号链接的绝对路径: {path_like}')
    resolved = raw.resolve()
    if reject_root and resolved.parent == resolved:
        raise CollectionError(code, '不能使用文件系统根目录作为状态目录')
    return resolved


def normalize_python_executable(python_executable=None) -> str:
    """Return absolute interpreter path while preserving venv symlink identity."""
    candidate = python_executable or sys.executable
    raw = Path(candidate).expanduser()
    if not raw.is_absolute():
        raise CollectionError('configuration', f'Python 解释器必须是绝对路径: {candidate}')
    return os.path.abspath(str(raw))


def default_service_dir(state_dir: Path) -> Path:
    """Place service runtime files beside state_dir so Collector.initialize() finds an unused path."""
    state_path = normalize_abs_no_symlink(state_dir, reject_root=True)
    return state_path.parent / f'{state_path.name}-service'


def default_plist_dir() -> Path:
    """Return the current user's LaunchAgents directory."""
    return Path.home() / 'Library' / 'LaunchAgents'


def plist_path_for(profile: str, plist_dir: Path | str | None = None) -> Path:
    """Compute the LaunchAgent plist path for a profile."""
    base = normalize_abs_no_symlink(plist_dir, code='configuration') if plist_dir else default_plist_dir()
    return base / f'{service_label(profile)}.plist'


def _fsync_dir(directory: Path) -> None:
    if os.name == 'nt':
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _ensure_private_dir(path: Path, mode: int = 0o700) -> Path:
    if path.is_symlink():
        raise CollectionError('state_path', f'目录不能是符号链接: {path}')
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    if path.is_symlink():
        raise CollectionError('state_path', f'目录不能是符号链接: {path}')
    return path


def _atomic_write_bytes(path: Path, content: bytes, *, file_mode: int = 0o600, dir_mode: int = 0o700) -> None:
    if path.is_symlink():
        raise CollectionError('state_path', f'目标文件不能是符号链接: {path}')
    _ensure_private_dir(path.parent, mode=dir_mode)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, file_mode)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _save_json_private(path: Path, data: dict) -> None:
    encoded = (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
    _atomic_write_bytes(path, encoded, file_mode=0o600, dir_mode=0o700)


def _load_json_if_exists(path: Path) -> dict | None:
    if not path.exists():
        return None
    if path.is_symlink():
        raise CollectionError('state_path', f'状态文件不能是符号链接: {path}')
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def sanitize_diagnostics(value):
    """Recursively redact tokens, secrets, enrollment codes, and raw chat payloads."""
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_text = str(k)
            lower = key_text.lower()
            if lower in SENSITIVE_KEYS or any(lower.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
                cleaned[key_text] = '[REDACTED]' if v not in (None, '') else v
            else:
                cleaned[key_text] = sanitize_diagnostics(v)
        return cleaned
    if isinstance(value, list):
        return [sanitize_diagnostics(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_diagnostics(item) for item in value]
    if isinstance(value, str):
        return BEARER_RE.sub('Bearer [REDACTED]', value)
    return value


def _append_jsonl(path: Path, entry: dict) -> None:
    if path.is_symlink():
        raise CollectionError('state_path', f'日志文件不能是符号链接: {path}')
    _ensure_private_dir(path.parent, mode=0o700)
    line = (json.dumps(sanitize_diagnostics(entry), ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_lock_bytes(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw.decode('utf-8', errors='replace'))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _read_fd_metadata(fd: int) -> dict:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096)
    except OSError:
        return {}
    return _parse_lock_bytes(raw)


def _is_lock_contended_error(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)


def _require_fcntl():
    """Keep parser registration and test discovery independent of POSIX locks."""
    if sys.platform == 'win32':
        raise CollectionError('unsupported_platform', 'Windows 不支持 mac 服务，请在 macOS 上运行')
    try:
        import fcntl
    except ModuleNotFoundError as exc:
        if exc.name != 'fcntl':
            raise
        raise CollectionError('unsupported_platform', 'mac 服务需要支持文件锁的 macOS Python 环境') from None
    return fcntl


class InstanceLock:
    """Exclusive fcntl.flock lock preventing duplicate resident collectors per state_dir."""

    def __init__(self, state_dir: Path | str, *, profile: str = 'default', service_dir: Path | str | None = None):
        self.state_dir = normalize_abs_no_symlink(state_dir, reject_root=True)
        self.profile = validate_profile(profile)
        self.service_dir = (
            normalize_abs_no_symlink(service_dir, code='state_path')
            if service_dir is not None
            else default_service_dir(self.state_dir)
        )
        self.lock_path = self.service_dir / 'collector.lock'
        self._fd: int | None = None
        self.stale_recovered = False
        self.recovered_stale_pid: int | None = None

    def acquire(self) -> 'InstanceLock':
        if self._fd is not None:
            return self
        fcntl = _require_fcntl()
        _ensure_private_dir(self.service_dir, mode=0o700)
        if self.lock_path.is_symlink():
            raise CollectionError('state_path', f'实例锁文件不能是符号链接: {self.lock_path}')
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            meta = _read_fd_metadata(fd)
            os.close(fd)
            if _is_lock_contended_error(exc):
                pid = meta.get('pid')
                pid_label = f'PID {pid}' if pid is not None else '未知 PID'
                raise LockContentionError(
                    f'已有采集实例正在运行 ({pid_label})；请先运行 mac status 查看状态或执行 mac stop 停止后再启动',
                    pid=pid,
                    started_at=meta.get('started_at'),
                    lock_path=self.lock_path,
                ) from None
            raise CollectionError('state_path', f'无法获取实例锁: {exc}') from exc

        existing = _read_fd_metadata(fd)
        if type(existing.get('pid')) is int:
            self.stale_recovered = True
            self.recovered_stale_pid = existing['pid']

        payload = (json.dumps({
            'pid': os.getpid(),
            'started_at': time.time(),
            'profile': self.profile,
            'version': VERSION,
        }, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, payload)
            os.fsync(fd)
        except Exception:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is None:
            return
        fcntl = _require_fcntl()
        fd = self._fd
        self._fd = None
        try:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.fsync(fd)
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> 'InstanceLock':
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def inspect_lock(state_dir: Path | str, service_dir: Path | str | None = None) -> dict:
    """Inspect single-instance lock state without creating or mutating lock metadata."""
    fcntl = _require_fcntl()
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    lock_path = norm_service / 'collector.lock'
    if lock_path.is_symlink():
        raise CollectionError('state_path', f'实例锁文件不能是符号链接: {lock_path}')
    if not lock_path.exists():
        return {
            'locked': False,
            'stale': False,
            'pid': None,
            'stale_pid': None,
            'started_at': None,
            'lock_path': str(lock_path),
        }
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        fd = os.open(lock_path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if _is_lock_contended_error(exc):
                meta = _read_fd_metadata(fd)
                return {
                    'locked': True,
                    'stale': False,
                    'pid': meta.get('pid'),
                    'stale_pid': None,
                    'started_at': meta.get('started_at'),
                    'lock_path': str(lock_path),
                }
            raise
        meta = _read_fd_metadata(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        stale_pid = meta.get('pid') if type(meta.get('pid')) is int else None
        return {
            'locked': False,
            'stale': stale_pid is not None,
            'pid': None,
            'stale_pid': stale_pid,
            'started_at': meta.get('started_at'),
            'lock_path': str(lock_path),
        }
    finally:
        os.close(fd)


def _service_state_path(service_dir: Path) -> Path:
    return service_dir / 'service-state.json'


def _service_log_path(service_dir: Path) -> Path:
    return service_dir / 'logs' / 'service.jsonl'


def _update_service_state(service_dir: Path, /, **updates) -> dict:
    _ensure_private_dir(service_dir, mode=0o700)
    path = _service_state_path(service_dir)
    current = _load_json_if_exists(path) or {}
    current.update(sanitize_diagnostics(updates))
    _save_json_private(path, current)
    return current


def _default_launchctl_runner(argv):
    return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)


def _default_reader_runner(argv):
    return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)


def _launchctl_is_missing(result) -> bool:
    combined = f'{getattr(result, "stderr", "")}\n{getattr(result, "stdout", "")}'.lower()
    return result.returncode in LAUNCHD_NOT_FOUND_RC or any(
        needle in combined for needle in ('could not find', 'no such process', 'not found', 'cannot find')
    )


def _parse_launchctl_print(stdout: str) -> dict:
    pid = None
    state = None
    last_exit_status = None
    pid_match = re.search(r'\bpid\s*=\s*(\d+)', stdout)
    if pid_match:
        pid = int(pid_match.group(1))
    state_match = re.search(r'\bstate\s*=\s*([A-Za-z0-9_-]+)', stdout)
    if state_match:
        state = state_match.group(1)
    exit_match = re.search(r'\blast exit code\s*=\s*(-?\d+)', stdout)
    if exit_match:
        last_exit_status = int(exit_match.group(1))
    running = state == 'running' or (pid is not None and pid > 0)
    return {
        'loaded': True,
        'running': running,
        'state': state,
        'pid': pid,
        'last_exit_status': last_exit_status,
    }


def _build_env_path(python_exe: str) -> str:
    entries = []
    py_parent = str(Path(python_exe).parent)
    for item in (
        py_parent,
        str(Path.home() / '.local' / 'bin'),
        '/opt/homebrew/bin',
        '/usr/local/bin',
        '/usr/bin',
        '/bin',
        '/usr/sbin',
        '/sbin',
    ):
        if item and item not in entries:
            entries.append(item)
    return ':'.join(entries)


def build_launch_agent_plist(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    python_executable: str | None = None,
    working_dir: Path | str | None = None,
    profile_mode: str = 'balanced',
    interval_seconds: float | None = None,
    max_backoff_seconds: float = 300.0,
    run_at_load: bool = True,
    defer_unsupported: bool = False,
    local_only: bool = False,
) -> dict:
    """Build a valid macOS LaunchAgent plist dictionary for the resident collector."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    python_exe = normalize_python_executable(python_executable)
    repo_dir = normalize_abs_no_symlink(working_dir or Path(__file__).resolve().parents[1], code='configuration')
    if profile_mode not in PROFILES or (interval_seconds is not None and
            (float(interval_seconds) <= 0 or float(max_backoff_seconds) < float(interval_seconds))):
        raise CollectionError('configuration', '轮询间隔必须大于零且最大退避不能小于轮询间隔')
    logs_dir = norm_service / 'logs'
    prog_args = [
        python_exe,
        '-m',
        'client',
        '--state-dir',
        str(norm_state),
        'mac',
        'run',
        '--profile',
        valid_profile,
        '--service-dir',
        str(norm_service),
        '--profile-mode', profile_mode,
        '--max-backoff',
        str(float(max_backoff_seconds)),
    ]
    if interval_seconds is not None:
        prog_args.extend(['--interval', str(float(interval_seconds))])
    if defer_unsupported:
        prog_args.append('--defer-unsupported')
    if local_only:
        prog_args.append('--local-only')
    return {
        'Label': service_label(valid_profile),
        'ProgramArguments': prog_args,
        'WorkingDirectory': str(repo_dir),
        'RunAtLoad': bool(run_at_load),
        'KeepAlive': {'SuccessfulExit': False},
        'ThrottleInterval': 30,
        'ProcessType': 'Background',
        'StandardOutPath': str(logs_dir / 'stdout.log'),
        'StandardErrorPath': str(logs_dir / 'stderr.log'),
        'EnvironmentVariables': {
            'PYTHONUNBUFFERED': '1',
            'PYTHONUTF8': '1',
            'PATH': _build_env_path(python_exe),
            **{k: os.environ[k] for k in (
                'W2F_READERD_RUNTIME', 'W2F_READERD_DISABLE', 'RION_WECHAT_READER_CONFIG'
            ) if k in os.environ},
        },
    }


def _client_summary_from_db(state_dir: Path) -> dict:
    db_path = state_dir / 'collector.sqlite3'
    enrolled = (state_dir / 'cloud.json').exists()
    if not db_path.exists():
        return {'initialized': False, 'enrolled': enrolled}
    try:
        status = Collector(state_dir).status()
    except (CollectionError, sqlite3.Error, OSError, ValueError) as exc:
        code = exc.code if isinstance(exc, CollectionError) else 'local_state_error'
        return {'initialized': True, 'enrolled': enrolled, 'error_code': code}
    return {
        'initialized': True,
        'enrolled': enrolled,
        'device_id': status.get('device_id'),
        'source_account': status.get('source_account'),
        'pending_count': status.get('pending_count', 0),
        'pending_bytes': status.get('pending_bytes', 0),
        'max_pending_bytes': status.get('max_pending_bytes', 0),
        'retained_count': status.get('retained_count', 0),
        'retained_bytes': status.get('retained_bytes', 0),
        'quarantined_count': status.get('quarantined_count', 0),
        'deferred_count': status.get('deferred_count', 0),
        'recovery_required': bool(status.get('recovery_required')),
        'reader_io': status.get('reader_io'),
        'stream_count': len(status.get('streams', [])),
        'progress': [{k: r.get(k) for k in ('id', 'captured_cursor', 'delivered_cursor', 'delivery_unknown')}
                     for r in status.get('streams', [])],
        'stream_error_codes': [
            {
                'stream_id': row.get('id'),
                'error_code': row.get('error_code'),
                'upload_error': row.get('upload_error'),
            }
            for row in status.get('streams', [])
            if row.get('error_code') or row.get('upload_error')
        ],
    }


def run_resident_loop(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    profile_mode: str = 'balanced',
    interval_seconds: float | None = None,
    max_backoff_seconds: float = 300.0,
    prune_interval_seconds: float = 3600.0,
    defer_unsupported: bool = False,
    local_only: bool = False,
    max_cycles: int | None = None,
    ignore_stopped: bool = False,
    install_signal_handlers: bool = True,
    stop_event: threading.Event | None = None,
    collector_factory=Collector,
    uploader_factory=Uploader,
    clock=time.time,
    sleep_fn=None,
) -> dict:
    """Run bounded periodic collection/upload cycles under single-instance lock with graceful shutdown."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    if profile_mode not in PROFILES:
        raise CollectionError('configuration', '未知采集预设')
    active, idle = PROFILES[profile_mode][3:]
    interval = float(active if interval_seconds is None else interval_seconds)
    max_backoff = float(max_backoff_seconds)
    prune_interval = float(prune_interval_seconds)
    if interval <= 0 or max_backoff < interval or prune_interval < 0:
        raise CollectionError('configuration', '运行间隔、退避或清理周期参数无效')
    if max_cycles is not None and max_cycles < 1:
        raise CollectionError('configuration', 'max_cycles 必须大于等于 1')

    saved_state = _load_json_if_exists(_service_state_path(norm_service)) or {}
    if saved_state.get('user_stopped') and not ignore_stopped:
        _append_jsonl(_service_log_path(norm_service), {
            'ts': clock(),
            'event': 'run_skipped_user_stopped',
            'profile': valid_profile,
        })
        return {
            'ok': True,
            'status': 'skipped_user_stopped',
            'profile': valid_profile,
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'cycles_completed': 0,
            'exit_code': 0,
        }

    collector = collector_factory(norm_state)
    if isinstance(collector, Collector):
        collector.poll.interval = interval_seconds or active
    if not collector.path.exists():
        return {
            'ok': False,
            'status': 'not_initialized',
            'error_code': 'not_initialized',
            'message': '采集状态库尚未初始化，请先完成 enroll 或 init',
            'profile': valid_profile,
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'cycles_completed': 0,
            'exit_code': 1,
        }

    if not local_only and not (norm_state / 'cloud.json').exists():
        return {
            'ok': False,
            'status': 'not_enrolled',
            'error_code': 'not_enrolled',
            'message': '尚未完成云端接入登记，未启动采集',
            'profile': valid_profile,
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'cycles_completed': 0,
            'exit_code': 1,
        }

    lock = InstanceLock(norm_state, profile=valid_profile, service_dir=norm_service)
    event = stop_event or threading.Event()
    wake = threading.Event()
    listener = rpc.Listener(wake)
    shutdown_signal = {'name': None}
    previous_handlers = {}

    def _handle_signal(signum, _frame):
        try:
            shutdown_signal['name'] = signal.Signals(signum).name
        except ValueError:
            shutdown_signal['name'] = str(signum)
        event.set()
        wake.set()

    def restore_handlers():
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)

    # stop_service can signal us as soon as acquire publishes our PID.
    acquired = False
    try:
        if install_signal_handlers and threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[sig] = signal.signal(sig, _handle_signal)
        lock.acquire()
        acquired = True
    except LockContentionError as exc:
        return {
            'ok': False,
            'status': 'already_running',
            'error_code': exc.code,
            'pid': exc.pid,
            'message': str(exc),
            'profile': valid_profile,
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'cycles_completed': 0,
            'exit_code': 2,
        }
    finally:
        if not acquired:
            restore_handlers()

    cycles_completed = 0
    consecutive_errors = 0
    attention_required = None
    last_error_code = None
    last_collect_at = saved_state.get('last_collect_at')
    last_upload_at = saved_state.get('last_upload_at')
    last_prune_at = float(saved_state.get('last_prune_at') or 0.0)
    current_backoff = interval
    final_status = 'completed'
    shutdown_reason = 'max_cycles'

    try:
        uploader = None if local_only else uploader_factory(collector, clock=clock)
        _update_service_state(
            norm_service,
            profile=valid_profile,
            state_dir=str(norm_state),
            service_dir=str(norm_service),
            **({'user_stopped': False} if ignore_stopped else {}),
            running_pid=os.getpid(),
            last_started_at=clock(),
            attention_required=None,
            stale_lock_recovered=lock.stale_recovered,
            recovered_stale_pid=lock.recovered_stale_pid,
        )
        _append_jsonl(_service_log_path(norm_service), {
            'ts': clock(),
            'event': 'run_started',
            'profile': valid_profile,
            'pid': os.getpid(),
            'local_only': local_only,
            'stale_lock_recovered': lock.stale_recovered,
        })

        checkpoint = clock()
        previous_error = None
        progress = None
        while not event.is_set() and (max_cycles is None or cycles_completed < max_cycles):
            if wake.is_set():
                wake.clear()
                collector.poll.last = None
            cycle_errors = []
            collect_status = upload_status = None
            try:
                collect_status = collector.collect(defer_unsupported=defer_unsupported)
                last_collect_at = clock()
                if isinstance(collector, Collector) and sleep_fn is None:
                    talkers = [row['talker'] for row in collect_status['streams']]
                    listener.start(collector.reader, talkers, profile_mode, interval_seconds)
                for row in (collect_status or {}).get('streams', []):
                    if row.get('error_code'):
                        cycle_errors.append(row['error_code'])
            except CollectionError as exc:
                cycle_errors.append(exc.code)

            if not local_only and not event.is_set():
                try:
                    upload_status = uploader.upload()
                    last_upload_at = clock()
                    for err in (upload_status or {}).get('errors', []):
                        if err.get('code'):
                            cycle_errors.append(err['code'])
                except CollectionError as exc:
                    cycle_errors.append(exc.code)

            attention_code = next((code for code in cycle_errors if code in ATTENTION_ERROR_CODES), None)
            if attention_code is not None:
                attention_required = attention_code
                last_error_code = attention_code
                cycles_completed += 1
                final_status = 'attention_required'
                shutdown_reason = f'attention:{attention_code}'
                _update_service_state(
                    norm_service,
                    last_cycle_at=clock(),
                    last_collect_at=last_collect_at,
                    last_upload_at=last_upload_at,
                    last_prune_at=last_prune_at or None,
                    consecutive_errors=consecutive_errors + 1,
                    last_error_code=last_error_code,
                    attention_required=attention_required,
                    cycles_completed=cycles_completed,
                )
                _append_jsonl(_service_log_path(norm_service), {
                    'ts': clock(),
                    'event': 'attention_required',
                    'error_code': attention_code,
                })
                break

            if cycle_errors:
                consecutive_errors += 1
                last_error_code = cycle_errors[0]
                current_backoff = min(max_backoff, interval * (2 ** min(consecutive_errors, 10)))
            else:
                consecutive_errors = 0
                last_error_code = None
                if interval_seconds is None and listener.client and not getattr(collector, 'advanced', False):
                    current_backoff = min(idle, current_backoff * 2 if cycles_completed else active)
                else:
                    current_backoff = interval
                if not local_only and not event.is_set() and (clock() - last_prune_at) >= prune_interval:
                    try:
                        uploader.prune()
                        last_prune_at = clock()
                    except CollectionError as exc:
                        if exc.code in ATTENTION_ERROR_CODES:
                            attention_required = exc.code
                            last_error_code = exc.code
                            cycles_completed += 1
                            final_status = 'attention_required'
                            shutdown_reason = f'attention:{exc.code}'
                            break
                        consecutive_errors += 1
                        last_error_code = exc.code
                        current_backoff = min(max_backoff, interval * (2 ** min(consecutive_errors, 10)))

            cycles_completed += 1
            cursors = tuple((r.get('id'), r.get('read_cursor'), r.get('error_code'))
                            for r in (collect_status or {}).get('streams', []))
            if (previous_error != last_error_code or getattr(collector, 'advanced', False)
                    or (progress is not None and cursors != progress)
                    or (upload_status or {}).get('acknowledged_count') or clock() - checkpoint >= 900):
                checkpoint = clock()
                _update_service_state(
                    norm_service,
                    last_cycle_at=clock(),
                    last_collect_at=last_collect_at,
                    last_upload_at=last_upload_at,
                    last_prune_at=last_prune_at or None,
                    consecutive_errors=consecutive_errors,
                    last_error_code=last_error_code,
                    attention_required=attention_required,
                    current_backoff_seconds=current_backoff,
                    cycles_completed=cycles_completed,
                )
            previous_error, progress = last_error_code, cursors

            if event.is_set() or (max_cycles is not None and cycles_completed >= max_cycles):
                break
            if sleep_fn is not None:
                sleep_fn(current_backoff)
            else:
                if listener.client:
                    deadline = time.monotonic() + current_backoff
                    while not event.is_set() and not wake.is_set():
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        wake.wait(min(left, .5) if stop_event is not None else left)
                else:
                    event.wait(current_backoff)

        if shutdown_signal['name'] is not None:
            final_status = 'stopped_by_signal'
            shutdown_reason = shutdown_signal['name']
        elif attention_required is not None:
            final_status = 'attention_required'
        elif event.is_set():
            final_status = 'stopped'
            shutdown_reason = 'stop_event'
        else:
            final_status = 'completed'
            shutdown_reason = 'max_cycles'
    finally:
        listener.close()
        try:
            _update_service_state(
                norm_service,
                running_pid=None,
                last_stopped_at=clock(),
                last_shutdown_reason=shutdown_reason,
                last_cycle_at=clock(),
                cycles_completed=cycles_completed,
                last_error_code=last_error_code,
                consecutive_errors=consecutive_errors,
                last_collect_at=last_collect_at,
                last_upload_at=last_upload_at,
                last_prune_at=last_prune_at or None,
                attention_required=attention_required,
            )
            _append_jsonl(_service_log_path(norm_service), {
                'ts': clock(),
                'event': 'run_stopped',
                'status': final_status,
                'reason': shutdown_reason,
                'cycles_completed': cycles_completed,
                'attention_required': attention_required,
            })
        finally:
            lock.release()
            restore_handlers()

    return sanitize_diagnostics({
        'ok': True,
        'status': final_status,
        'exit_code': 0,
        'profile': valid_profile,
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'cycles_completed': cycles_completed,
        'consecutive_errors': consecutive_errors,
        'attention_required': attention_required,
        'last_error_code': last_error_code,
        'stale_lock_recovered': lock.stale_recovered,
        'recovered_stale_pid': lock.recovered_stale_pid,
        'signal': shutdown_signal['name'],
    })


def install_service(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    python_executable: str | None = None,
    working_dir: Path | str | None = None,
    profile_mode: str = 'balanced',
    interval_seconds: float | None = None,
    max_backoff_seconds: float = 300.0,
    run_at_load: bool = True,
    defer_unsupported: bool = False,
    local_only: bool = False,
    wrapper_path: Path | str | None = None,
    start: bool = False,
    dry_run: bool = False,
    launchctl_runner=None,
    uid: int | None = None,
    clock=time.time,
) -> dict:
    """Write a macOS LaunchAgent plist for the profile without mutating state_dir."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    python_exe = normalize_python_executable(python_executable)
    if not dry_run:
        py_path = Path(python_exe)
        if not py_path.is_file() or not os.access(py_path, os.X_OK):
            raise CollectionError('configuration', f'Python 解释器不存在或不可执行: {python_exe}')
    repo_dir = normalize_abs_no_symlink(working_dir or Path(__file__).resolve().parents[1], code='configuration')
    if not repo_dir.is_dir():
        raise CollectionError('configuration', f'工作目录不存在: {repo_dir}')

    plist = build_launch_agent_plist(
        norm_state,
        profile=valid_profile,
        service_dir=norm_service,
        python_executable=python_exe,
        working_dir=repo_dir,
        profile_mode=profile_mode,
        interval_seconds=interval_seconds,
        max_backoff_seconds=max_backoff_seconds,
        run_at_load=run_at_load,
        defer_unsupported=defer_unsupported,
        local_only=local_only,
    )
    plist_bytes = plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True)
    norm_wrapper = None
    if wrapper_path is not None:
        norm_wrapper = str(normalize_abs_no_symlink(wrapper_path, code='configuration'))

    if not dry_run:
        _ensure_private_dir(norm_service, mode=0o700)
        _ensure_private_dir(norm_service / 'logs', mode=0o700)
        _atomic_write_bytes(plist_path, plist_bytes, file_mode=0o644, dir_mode=0o755)
        existing = _load_json_if_exists(_service_state_path(norm_service)) or {}
        _update_service_state(
            norm_service,
            installed=True,
            installed_at=clock(),
            version=VERSION,
            profile=valid_profile,
            label=plist['Label'],
            plist_path=str(plist_path),
            state_dir=str(norm_state),
            service_dir=str(norm_service),
            autostart_enabled=bool(run_at_load),
            user_stopped=bool(existing.get('user_stopped', False)),
            wrapper_path=norm_wrapper if norm_wrapper is not None else existing.get('wrapper_path'),
        )
        _append_jsonl(_service_log_path(norm_service), {
            'ts': clock(),
            'event': 'service_installed',
            'label': plist['Label'],
            'plist_path': str(plist_path),
            'run_at_load': bool(run_at_load),
        })

    start_result = None
    if start and not dry_run:
        start_result = start_service(
            norm_state,
            profile=valid_profile,
            service_dir=norm_service,
            plist_dir=plist_path.parent,
            launchctl_runner=launchctl_runner,
            uid=uid,
            clock=clock,
        )

    return {
        'ok': True,
        'action': 'install',
        'dry_run': bool(dry_run),
        'profile': valid_profile,
        'label': plist['Label'],
        'plist_path': str(plist_path),
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'logs_dir': str(norm_service / 'logs'),
        'run_at_load': bool(run_at_load),
        'plist': plist,
        'started': start_result,
    }


def set_autostart(
    state_dir: Path | str,
    *,
    enabled: bool,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    dry_run: bool = False,
    clock=time.time,
) -> dict:
    """Toggle RunAtLoad in the LaunchAgent plist without disturbing user_stopped state."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    if plist_path.is_symlink():
        raise CollectionError('configuration', f'LaunchAgent plist 不能是符号链接: {plist_path}')
    if not plist_path.exists():
        raise CollectionError('service_not_installed', f'未找到 LaunchAgent 配置，请先执行 mac install: {plist_path}')
    try:
        plist = plistlib.loads(plist_path.read_bytes())
    except (OSError, plistlib.InvalidFileException) as exc:
        raise CollectionError('configuration', f'LaunchAgent plist 格式无效: {exc}') from exc

    plist['RunAtLoad'] = bool(enabled)
    if not dry_run:
        _atomic_write_bytes(
            plist_path,
            plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True),
            file_mode=0o644,
            dir_mode=0o755,
        )
        _update_service_state(
            norm_service,
            autostart_enabled=bool(enabled),
            autostart_updated_at=clock(),
        )
        _append_jsonl(_service_log_path(norm_service), {
            'ts': clock(),
            'event': 'autostart_updated',
            'autostart_enabled': bool(enabled),
        })

    return {
        'ok': True,
        'action': 'autostart',
        'dry_run': bool(dry_run),
        'profile': valid_profile,
        'label': plist.get('Label', service_label(valid_profile)),
        'plist_path': str(plist_path),
        'autostart_enabled': bool(enabled),
    }


def start_service(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    dry_run: bool = False,
    launchctl_runner=None,
    uid: int | None = None,
    clock=time.time,
) -> dict:
    """Enable, bootstrap if needed, and kickstart the LaunchAgent unless already locked."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    if plist_path.is_symlink():
        raise CollectionError('configuration', f'LaunchAgent plist 不能是符号链接: {plist_path}')
    if not plist_path.exists():
        raise CollectionError('service_not_installed', f'未找到 LaunchAgent 配置，请先执行 mac install: {plist_path}')

    label = service_label(valid_profile)
    lock_info = inspect_lock(norm_state, norm_service)
    if lock_info['locked']:
        return {
            'ok': True,
            'action': 'start',
            'dry_run': bool(dry_run),
            'already_running': True,
            'pid': lock_info['pid'],
            'profile': valid_profile,
            'label': label,
            'plist_path': str(plist_path),
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'commands': [],
        }

    effective_uid = os.getuid() if uid is None else int(uid)
    domain_target = f'gui/{effective_uid}'
    service_target = f'{domain_target}/{label}'
    enable_cmd = ['launchctl', 'enable', service_target]
    print_cmd = ['launchctl', 'print', service_target]
    bootstrap_cmd = ['launchctl', 'bootstrap', domain_target, str(plist_path)]
    kickstart_cmd = ['launchctl', 'kickstart', service_target]

    if dry_run:
        return {
            'ok': True,
            'action': 'start',
            'dry_run': True,
            'already_running': False,
            'pid': None,
            'profile': valid_profile,
            'label': label,
            'plist_path': str(plist_path),
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'commands': [enable_cmd, print_cmd, bootstrap_cmd, kickstart_cmd],
        }

    runner = launchctl_runner or _default_launchctl_runner
    _update_service_state(
        norm_service,
        user_stopped=False,
        attention_required=None,
        last_start_requested_at=clock(),
    )
    executed = []
    for cmd in (enable_cmd,):
        res = runner(cmd)
        executed.append(cmd)
        if res.returncode != 0:
            raise CollectionError('launchctl_failed', f'launchctl 执行失败 ({cmd[1]}): rc={res.returncode}')

    probe = runner(print_cmd)
    executed.append(print_cmd)
    if probe.returncode != 0:
        boot = runner(bootstrap_cmd)
        executed.append(bootstrap_cmd)
        if boot.returncode != 0:
            raise CollectionError('launchctl_failed', f'launchctl bootstrap 失败: rc={boot.returncode}')

    kick = runner(kickstart_cmd)
    executed.append(kickstart_cmd)
    if kick.returncode != 0:
        raise CollectionError('launchctl_failed', f'launchctl kickstart 失败: rc={kick.returncode}')

    _append_jsonl(_service_log_path(norm_service), {
        'ts': clock(),
        'event': 'service_started',
        'label': label,
    })
    return {
        'ok': True,
        'action': 'start',
        'dry_run': False,
        'already_running': False,
        'pid': None,
        'profile': valid_profile,
        'label': label,
        'plist_path': str(plist_path),
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'commands': executed,
    }


def stop_service(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    dry_run: bool = False,
    launchctl_runner=None,
    kill_fn=os.kill,
    wait_seconds: float = 2.0,
    sleep_fn=time.sleep,
    uid: int | None = None,
    clock=time.time,
) -> dict:
    """Disable and bootout LaunchAgent, persist user_stopped=True, and SIGTERM any live lock holder."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    label = service_label(valid_profile)
    effective_uid = os.getuid() if uid is None else int(uid)
    service_target = f'gui/{effective_uid}/{label}'
    disable_cmd = ['launchctl', 'disable', service_target]
    bootout_cmd = ['launchctl', 'bootout', service_target]

    if dry_run:
        return {
            'ok': True,
            'action': 'stop',
            'dry_run': True,
            'profile': valid_profile,
            'label': label,
            'plist_path': str(plist_path),
            'state_dir': str(norm_state),
            'service_dir': str(norm_service),
            'user_stopped': True,
            'commands': [disable_cmd, bootout_cmd],
            'signaled_pid': None,
        }

    _update_service_state(
        norm_service,
        user_stopped=True,
        stopped_at=clock(),
        running_pid=None,
    )
    runner = launchctl_runner or _default_launchctl_runner
    executed = []
    booted_out = False

    dis = runner(disable_cmd)
    executed.append(disable_cmd)
    if dis.returncode != 0 and not _launchctl_is_missing(dis):
        raise CollectionError('launchctl_failed', f'launchctl disable 失败: rc={dis.returncode}')

    boot = runner(bootout_cmd)
    executed.append(bootout_cmd)
    if boot.returncode == 0:
        booted_out = True
    elif not _launchctl_is_missing(boot):
        raise CollectionError('launchctl_failed', f'launchctl bootout 失败: rc={boot.returncode}')

    signaled_pid = None
    lock_info = inspect_lock(norm_state, norm_service)
    if lock_info['locked'] and type(lock_info.get('pid')) is int and lock_info['pid'] != os.getpid():
        signaled_pid = lock_info['pid']
        try:
            kill_fn(signaled_pid, signal.SIGTERM)
        except ProcessLookupError:
            signaled_pid = None
        if signaled_pid is not None and wait_seconds > 0:
            deadline = clock() + wait_seconds
            while clock() < deadline:
                if not inspect_lock(norm_state, norm_service)['locked']:
                    break
                sleep_fn(min(0.05, max(0.0, deadline - clock())))

    lock_after = inspect_lock(norm_state, norm_service)
    _append_jsonl(_service_log_path(norm_service), {
        'ts': clock(),
        'event': 'service_stopped',
        'label': label,
        'booted_out': booted_out,
        'signaled_pid': signaled_pid,
    })
    return {
        'ok': True,
        'action': 'stop',
        'dry_run': False,
        'profile': valid_profile,
        'label': label,
        'plist_path': str(plist_path),
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'user_stopped': True,
        'booted_out': booted_out,
        'signaled_pid': signaled_pid,
        'still_locked': lock_after['locked'],
        'commands': executed,
    }


def _query_launchd(label: str, *, launchctl_runner=None, uid: int | None = None) -> dict:
    effective_uid = os.getuid() if uid is None else int(uid)
    service_target = f'gui/{effective_uid}/{label}'
    if launchctl_runner is None and sys.platform != 'darwin':
        return {'supported': False, 'loaded': False, 'running': False, 'pid': None, 'last_exit_status': None}
    runner = launchctl_runner or _default_launchctl_runner
    try:
        res = runner(['launchctl', 'print', service_target])
    except OSError as exc:
        return {'supported': True, 'loaded': False, 'running': False, 'error': str(exc)}
    if res.returncode != 0:
        return {
            'supported': True,
            'loaded': False,
            'running': False,
            'pid': None,
            'last_exit_status': None,
        }
    parsed = _parse_launchctl_print(res.stdout or '')
    parsed['supported'] = True
    return parsed


def service_status(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    launchctl_runner=None,
    uid: int | None = None,
) -> dict:
    """Return read-only, sanitized status across LaunchAgent, instance lock, and client queue."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    label = service_label(valid_profile)
    plist_data = None
    plist_valid = False
    if plist_path.exists() and not plist_path.is_symlink():
        try:
            plist_data = plistlib.loads(plist_path.read_bytes())
            plist_valid = isinstance(plist_data, dict)
        except (OSError, plistlib.InvalidFileException):
            plist_data = None

    state_meta = _load_json_if_exists(_service_state_path(norm_service)) or {}
    lock_info = inspect_lock(norm_state, norm_service)
    launchd_info = _query_launchd(label, launchctl_runner=launchctl_runner, uid=uid)
    client_info = _client_summary_from_db(norm_state)

    autostart_enabled = (
        bool(plist_data.get('RunAtLoad'))
        if isinstance(plist_data, dict) and 'RunAtLoad' in plist_data
        else state_meta.get('autostart_enabled')
    )
    user_stopped = bool(state_meta.get('user_stopped', False))
    running = bool(lock_info['locked'] or launchd_info.get('running'))

    return sanitize_diagnostics({
        'ok': True,
        'profile': valid_profile,
        'label': label,
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'plist_path': str(plist_path),
        'plist_installed': plist_path.exists(),
        'plist_valid': plist_valid,
        'running': running,
        'autostart_enabled': autostart_enabled,
        'user_stopped': user_stopped,
        'launchd': launchd_info,
        'lock': lock_info,
        'service_state': state_meta,
        'client': client_info,
    })


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def uninstall_service(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    wrapper_path: Path | str | None = None,
    dry_run: bool = False,
    launchctl_runner=None,
    kill_fn=os.kill,
    uid: int | None = None,
    clock=time.time,
) -> dict:
    """Stop and remove LaunchAgent registration while strictly preserving SQLite, queue, recovery copies, and logs."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    if plist_path.is_symlink():
        raise CollectionError('unsafe_uninstall_path', f'拒绝移除符号链接 plist: {plist_path}')

    saved_state = _load_json_if_exists(_service_state_path(norm_service)) or {}
    effective_wrapper = wrapper_path or saved_state.get('wrapper_path')
    norm_wrapper = None
    if effective_wrapper:
        norm_wrapper = normalize_abs_no_symlink(effective_wrapper, code='unsafe_uninstall_path')
        if norm_wrapper.is_dir():
            raise CollectionError('unsafe_uninstall_path', f'wrapper 路径不能是目录: {norm_wrapper}')
        if _is_within(norm_wrapper, norm_state) or _is_within(norm_wrapper, norm_service / 'logs'):
            raise CollectionError('unsafe_uninstall_path', f'拒绝移除位于状态或日志目录内的路径: {norm_wrapper}')

    stop_result = stop_service(
        norm_state,
        profile=valid_profile,
        service_dir=norm_service,
        plist_dir=plist_path.parent,
        dry_run=dry_run,
        launchctl_runner=launchctl_runner,
        kill_fn=kill_fn,
        uid=uid,
        clock=clock,
    )

    targets = [plist_path] + ([norm_wrapper] if norm_wrapper is not None else [])
    removed_paths = []
    planned_removals = [str(p) for p in targets if p.exists()]
    if not dry_run:
        for target in targets:
            if target.exists():
                target.unlink()
                removed_paths.append(str(target))
        if norm_service.exists() or plist_path.exists() or saved_state:
            _update_service_state(
                norm_service,
                installed=False,
                uninstalled_at=clock(),
                user_stopped=True,
                wrapper_path=None,
            )
            _append_jsonl(_service_log_path(norm_service), {
                'ts': clock(),
                'event': 'service_uninstalled',
                'removed_paths': removed_paths,
            })

    preserved_candidates = [
        norm_state,
        norm_state / 'collector.sqlite3',
        norm_state / 'cloud.json',
        norm_state / 'enrollment-result.json',
        norm_service / 'logs',
        norm_service / 'service-state.json',
    ]
    preserved_paths = [str(p) for p in preserved_candidates if p.exists()]
    if str(norm_state) not in preserved_paths:
        preserved_paths.insert(0, str(norm_state))

    return sanitize_diagnostics({
        'ok': True,
        'action': 'uninstall',
        'dry_run': bool(dry_run),
        'profile': valid_profile,
        'label': service_label(valid_profile),
        'removed_paths': removed_paths,
        'planned_removals': planned_removals,
        'preserved_paths': preserved_paths,
        'preserved_summary': _client_summary_from_db(norm_state),
        'stop': stop_result,
        'cloud_authorization_note': '本机仅移除了 LaunchAgent 与服务注册，未删除本地数据库、待上传队列、恢复副本或日志；如需停用云端设备授权，请由管理员在云端后台单独操作。',
    })


def _resolve_reader_candidate(explicit_reader, state_dir: Path) -> Path | None:
    if explicit_reader:
        return Path(explicit_reader).expanduser()
    db_path = state_dir / 'collector.sqlite3'
    if db_path.exists() and not db_path.is_symlink():
        try:
            with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2) as db:
                row = db.execute("SELECT value FROM metadata WHERE key='reader'").fetchone()
                if row and row[0]:
                    return Path(row[0])
        except sqlite3.Error:
            pass
    discovered = shutil.which('rion-wechat-cli')
    if discovered:
        return Path(discovered)
    fallback = Path.home() / '.local' / 'bin' / 'rion-wechat-cli'
    return fallback if fallback.exists() else None


def _dir_permissions_private(path: Path) -> bool:
    if os.name == 'nt' or not path.exists():
        return True
    return (path.stat().st_mode & 0o077) == 0


def _disk_free_bytes(path: Path) -> int | None:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _default_https_opener(ca_file: Path):
    context = ssl.create_default_context(cafile=str(ca_file))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
        urllib.request.HTTPSHandler(context=context),
    )


def _validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != 'https'
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError('Cloud URL must be a plain https://origin endpoint without path, query, or credentials')
    return url.rstrip('/')


def run_doctor(
    state_dir: Path | str,
    *,
    profile: str = 'default',
    service_dir: Path | str | None = None,
    plist_dir: Path | str | None = None,
    reader: Path | str | None = None,
    live_reader_probe: bool = False,
    check_cloud: bool = False,
    cloud_url: str | None = None,
    ca_file: Path | str | None = None,
    launchctl_runner=None,
    reader_runner=None,
    https_opener=None,
    uid: int | None = None,
) -> dict:
    """Run sanitized diagnostics covering runtime, reader, state DB, enrollment, LaunchAgent, lock, and cloud."""
    valid_profile = validate_profile(profile)
    norm_state = normalize_abs_no_symlink(state_dir, reject_root=True)
    norm_service = (
        normalize_abs_no_symlink(service_dir, code='state_path')
        if service_dir is not None
        else default_service_dir(norm_state)
    )
    plist_path = plist_path_for(valid_profile, plist_dir)
    checks = {}

    # 1. Python
    py_ok = sys.version_info >= (3, 10)
    checks['python'] = {
        'status': 'pass' if py_ok else 'fail',
        'version': platform.python_version(),
        'executable': os.path.abspath(sys.executable),
    }

    # 2. Platform
    checks['platform'] = {
        'status': 'pass' if sys.platform == 'darwin' else 'warn',
        'system': sys.platform,
        'machine': platform.machine(),
        'release': platform.release(),
    }

    # 3. Reader
    reader_candidate = _resolve_reader_candidate(reader, norm_state)
    reader_check = {
        'status': 'fail',
        'path': str(reader_candidate) if reader_candidate is not None else None,
        'exists': False,
        'executable': False,
    }
    if reader_candidate is not None:
        exists = reader_candidate.is_file()
        executable = exists and os.access(reader_candidate, os.X_OK)
        reader_check['exists'] = exists
        reader_check['executable'] = executable
        if executable:
            reader_check['status'] = 'pass'
            if live_reader_probe:
                rr = reader_runner or _default_reader_runner
                try:
                    probe = rr([str(reader_candidate), 'doctor'])
                    reader_check['live_probe_attempted'] = True
                    reader_check['returncode'] = int(probe.returncode)
                    probe_ok = probe.returncode == 0
                    parsed_count = None
                    try:
                        parsed = json.loads(probe.stdout or '{}')
                        if isinstance(parsed, dict):
                            if parsed.get('ok') is False:
                                probe_ok = False
                            if isinstance(parsed.get('checks'), list):
                                parsed_count = len(parsed['checks'])
                    except ValueError:
                        pass
                    reader_check['probe_ok'] = probe_ok
                    if parsed_count is not None:
                        reader_check['probe_check_count'] = parsed_count
                    if not probe_ok:
                        reader_check['status'] = 'fail'
                except (OSError, subprocess.SubprocessError):
                    reader_check['live_probe_attempted'] = True
                    reader_check['probe_ok'] = False
                    reader_check['status'] = 'fail'
    checks['reader'] = reader_check

    # 4. State directory
    state_exists = norm_state.exists()
    state_private = _dir_permissions_private(norm_state)
    free_bytes = _disk_free_bytes(norm_state)
    if not state_exists:
        state_status = 'warn'
        state_note = '状态目录尚未创建（将在首次 enroll 或 init 时创建）'
    elif not state_private:
        state_status = 'warn'
        state_note = '状态目录权限过宽，建议设为 0700'
    else:
        state_status = 'pass'
        state_note = '状态目录就绪'
    checks['state_dir'] = {
        'status': state_status,
        'path': str(norm_state),
        'exists': state_exists,
        'private_permissions': state_private,
        'free_bytes': free_bytes,
        'note': state_note,
    }

    # 5. Database
    db_path = norm_state / 'collector.sqlite3'
    if not db_path.exists():
        checks['database'] = {
            'status': 'warn',
            'path': str(db_path),
            'exists': False,
            'note': '状态数据库尚未初始化',
        }
    elif db_path.is_symlink():
        checks['database'] = {
            'status': 'fail',
            'path': str(db_path),
            'exists': True,
            'error_code': 'state_path',
        }
    else:
        try:
            with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2) as ro_db:
                row = ro_db.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
                db_format = row[0] if row else None
            client_summary = _client_summary_from_db(norm_state)
            if client_summary.get('error_code'):
                checks['database'] = {
                    'status': 'fail',
                    'path': str(db_path),
                    'exists': True,
                    'format': db_format,
                    'error_code': client_summary['error_code'],
                }
            else:
                checks['database'] = {
                    'status': 'warn' if client_summary.get('recovery_required') else 'pass',
                    'path': str(db_path),
                    'exists': True,
                    'format': db_format,
                    **client_summary,
                }
        except (sqlite3.Error, OSError) as exc:
            checks['database'] = {
                'status': 'fail',
                'path': str(db_path),
                'exists': True,
                'error_code': 'local_state_error',
                'note': f'数据库不可读: {type(exc).__name__}',
            }

    # 6. Enrollment
    cloud_path = norm_state / 'cloud.json'
    result_path = norm_state / 'enrollment-result.json'
    pending_path = norm_state / 'enrollment-pending.json'
    enroll_check = {
        'status': 'warn',
        'enrolled': False,
        'cloud_config_exists': cloud_path.exists(),
        'enrollment_result_exists': result_path.exists(),
        'enrollment_pending_exists': pending_path.exists(),
    }
    cloud_cfg = None
    if cloud_path.exists():
        try:
            cloud_cfg = private_json(cloud_path)
            creds = cloud_cfg.get('credentials') if isinstance(cloud_cfg, dict) else None
            url_str = cloud_cfg.get('url') if isinstance(cloud_cfg, dict) else None
            ca_name = cloud_cfg.get('ca') if isinstance(cloud_cfg, dict) else None
            ca_target = (norm_state / ca_name) if isinstance(ca_name, str) and ca_name else None
            token_present = isinstance(creds, dict) and isinstance(creds.get('token'), str) and bool(creds['token'])
            ca_ok = bool(ca_target and ca_target.is_file() and not ca_target.is_symlink())
            host = urllib.parse.urlsplit(url_str).netloc if isinstance(url_str, str) else None
            valid_cloud = bool(token_present and ca_ok and host)
            enroll_check.update({
                'status': 'warn' if (not valid_cloud or pending_path.exists()) else 'pass',
                'enrolled': valid_cloud,
                'token_present': token_present,
                'auth_version': creds.get('auth_version') if isinstance(creds, dict) else None,
                'cloud_host': host,
                'ca_exists': ca_ok,
            })
            if not valid_cloud:
                enroll_check['status'] = 'fail'
        except (CollectionError, OSError, ValueError) as exc:
            code = exc.code if isinstance(exc, CollectionError) else 'cloud_configuration'
            enroll_check.update({'status': 'fail', 'error_code': code})
    checks['enrollment'] = enroll_check

    # 7. LaunchAgent
    svc_status = service_status(
        norm_state,
        profile=valid_profile,
        service_dir=norm_service,
        plist_dir=plist_path.parent,
        launchctl_runner=launchctl_runner,
        uid=uid,
    )
    if not svc_status['plist_installed']:
        la_status = 'warn'
    elif not svc_status['plist_valid']:
        la_status = 'fail'
    else:
        la_status = 'pass'
    checks['launch_agent'] = {
        'status': la_status,
        'label': svc_status['label'],
        'plist_path': svc_status['plist_path'],
        'plist_installed': svc_status['plist_installed'],
        'plist_valid': svc_status['plist_valid'],
        'running': svc_status['running'],
        'autostart_enabled': svc_status['autostart_enabled'],
        'user_stopped': svc_status['user_stopped'],
        'launchd': svc_status['launchd'],
    }

    # 8. Instance Lock
    lock_info = svc_status['lock']
    checks['instance_lock'] = {
        'status': 'warn' if lock_info['stale'] else 'pass',
        **lock_info,
    }

    # 9. Cloud HTTPS
    if not check_cloud:
        checks['cloud_https'] = {'status': 'skip', 'checked': False}
    else:
        target_url = cloud_url or (cloud_cfg.get('url') if isinstance(cloud_cfg, dict) else None)
        target_ca = (
            Path(ca_file).expanduser()
            if ca_file is not None
            else (norm_state / cloud_cfg['ca'] if isinstance(cloud_cfg, dict) and cloud_cfg.get('ca') else None)
        )
        cloud_check = {'status': 'fail', 'checked': True, 'tls_verified': False, 'reachable': False}
        try:
            if not target_url or not target_ca:
                raise ValueError('Missing cloud URL or CA file')
            clean_url = _validate_https_url(str(target_url))
            if not target_ca.is_file() or target_ca.is_symlink():
                raise ValueError('Invalid CA file')
            cloud_check['cloud_host'] = urllib.parse.urlsplit(clean_url).netloc
            opener = https_opener(target_ca) if https_opener is not None else _default_https_opener(target_ca)
            req = urllib.request.Request(clean_url + '/health/ready')
            try:
                with opener.open(req, timeout=10) as resp:
                    http_status = int(getattr(resp, 'status', 200))
                    resp.read(4096)
                cloud_check['tls_verified'] = True
                cloud_check['health_http_status'] = http_status
                cloud_check['reachable'] = 200 <= http_status < 300
            except urllib.error.HTTPError as exc:
                cloud_check['tls_verified'] = True
                cloud_check['health_http_status'] = int(exc.code)
                cloud_check['reachable'] = False

            if isinstance(cloud_cfg, dict) and isinstance(cloud_cfg.get('credentials'), dict):
                token = cloud_cfg['credentials'].get('token')
                if isinstance(token, str) and token:
                    sess_req = urllib.request.Request(
                        clean_url + '/api/v1/session',
                        headers={'Authorization': 'Bearer ' + token},
                    )
                    try:
                        with opener.open(sess_req, timeout=10) as sresp:
                            s_status = int(getattr(sresp, 'status', 200))
                            sresp.read(4096)
                        cloud_check['session_http_status'] = s_status
                        cloud_check['session_authorized'] = s_status == 200
                    except urllib.error.HTTPError as exc:
                        cloud_check['session_http_status'] = int(exc.code)
                        cloud_check['session_authorized'] = False
            ok_cloud = cloud_check['reachable'] and cloud_check.get('session_authorized', True)
            cloud_check['status'] = 'pass' if ok_cloud else 'fail'
        except (ValueError, ssl.SSLError, urllib.error.URLError, OSError) as exc:
            cloud_check['error'] = type(exc).__name__
            cloud_check['status'] = 'fail'
        checks['cloud_https'] = cloud_check

    fail_names = [name for name, item in checks.items() if item.get('status') == 'fail']
    warn_names = [name for name, item in checks.items() if item.get('status') == 'warn']
    overall_ok = len(fail_names) == 0
    if not overall_ok:
        human_summary = f'诊断发现 {len(fail_names)} 项失败（{", ".join(fail_names)}）和 {len(warn_names)} 项提醒。'
    elif warn_names:
        human_summary = f'诊断通过（存在 {len(warn_names)} 项待完成或提醒：{", ".join(warn_names)}）。'
    else:
        human_summary = '全部启用检查项均通过，采集客户端处于就绪状态。'

    return sanitize_diagnostics({
        'ok': overall_ok,
        'version': VERSION,
        'profile': valid_profile,
        'state_dir': str(norm_state),
        'service_dir': str(norm_service),
        'plist_path': str(plist_path),
        'checks': checks,
        'human_summary': human_summary,
    })


def format_doctor_human(report: dict) -> str:
    """Render a concise human-readable diagnostic summary without exposing secrets."""
    lines = [
        f"w2f Mac 采集客户端诊断 (v{report.get('version')}, profile={report.get('profile')})",
        f"状态目录: {report.get('state_dir')}",
        f"服务目录: {report.get('service_dir')}",
        f"LaunchAgent: {report.get('plist_path')}",
        '',
    ]
    for name, item in report.get('checks', {}).items():
        status = str(item.get('status', 'unknown')).upper()
        detail_parts = []
        for field in ('version', 'system', 'path', 'exists', 'executable', 'enrolled', 'plist_installed', 'running', 'locked', 'stale', 'reachable', 'error_code', 'note'):
            if field in item and item[field] is not None:
                detail_parts.append(f'{field}={item[field]}')
        detail = ', '.join(detail_parts)
        lines.append(f'[{status:4s}] {name}: {detail}')
    lines.append('')
    lines.append(report.get('human_summary', ''))
    return '\n'.join(lines)


def register_mac_subparser(root_subparsers) -> None:
    """Register `client mac <subcommand>` onto the root client argparse subparsers."""
    mac_parser = root_subparsers.add_parser(
        'mac',
        help='macOS 单实例常驻服务、LaunchAgent 管理与脱敏诊断',
    )
    mac_parser.add_argument('--state-dir', dest='mac_state_dir', help='客户端独立状态目录（默认按 profile 隔离）')
    mac_parser.add_argument('--service-dir', dest='mac_service_dir', help='Mac 服务运行与日志目录（默认与 state-dir 同级）')
    mac_parser.add_argument('--profile', dest='mac_profile', default='default', help='隔离配置名（默认 default）')
    mac_sub = mac_parser.add_subparsers(dest='mac_command', required=True)

    def add_common(p, *, with_plist=False, with_dry_run=False):
        p.add_argument('--state-dir', dest='sub_state_dir', help='客户端独立状态目录（默认按 profile 隔离）')
        p.add_argument('--service-dir', dest='sub_service_dir', help='Mac 服务运行与日志目录')
        p.add_argument('--profile', dest='sub_profile', help='隔离配置名')
        p.add_argument('--json', action='store_true', help='以 JSON 格式输出结果')
        if with_plist:
            p.add_argument('--plist-dir', help='LaunchAgent plist 目录（默认 ~/Library/LaunchAgents）')
        if with_dry_run:
            p.add_argument('--dry-run', action='store_true', help='仅输出计划变更，不实际写入或调用 launchctl')

    p_run = mac_sub.add_parser('run', help='在前台或 launchd 下运行单实例采集上传循环')
    add_common(p_run)
    p_run.add_argument('--interval', type=float)
    p_run.add_argument('--profile-mode', choices=PROFILES, default='balanced')
    p_run.add_argument('--max-backoff', type=float, default=300.0)
    p_run.add_argument('--prune-interval', type=float, default=3600.0)
    p_run.add_argument('--defer-unsupported', action='store_true')
    p_run.add_argument('--local-only', action='store_true')
    p_run.add_argument('--max-cycles', type=int)
    p_run.add_argument('--ignore-stopped', action='store_true')

    p_install = mac_sub.add_parser('install', help='安装用户级 LaunchAgent 配置')
    add_common(p_install, with_plist=True, with_dry_run=True)
    p_install.add_argument('--python', dest='python_executable', help='指定 venv/Python 绝对路径')
    p_install.add_argument('--working-dir', help='指定仓库工作目录')
    p_install.add_argument('--interval', type=float)
    p_install.add_argument('--profile-mode', choices=PROFILES, default='balanced')
    p_install.add_argument('--max-backoff', type=float, default=300.0)
    p_install.add_argument('--no-run-at-load', action='store_true')
    p_install.add_argument('--defer-unsupported', action='store_true')
    p_install.add_argument('--local-only', action='store_true')
    p_install.add_argument('--wrapper-path', help='可选独立启动脚本路径（uninstall 时一并清理）')
    p_install.add_argument('--start', action='store_true', help='安装后立即启动服务')

    p_start = mac_sub.add_parser('start', help='启动 Mac 常驻采集服务（已运行则返回现有状态）')
    add_common(p_start, with_plist=True, with_dry_run=True)

    p_stop = mac_sub.add_parser('stop', help='安全停止服务并保持跨重启停用，直到再次启动')
    add_common(p_stop, with_plist=True, with_dry_run=True)
    p_stop.add_argument('--wait-seconds', type=float, default=2.0)

    p_status = mac_sub.add_parser('status', help='查看 LaunchAgent、实例锁与本地队列状态')
    add_common(p_status, with_plist=True)

    p_autostart = mac_sub.add_parser('autostart', help='开启或关闭登录自启（RunAtLoad）')
    add_common(p_autostart, with_plist=True, with_dry_run=True)
    group = p_autostart.add_mutually_exclusive_group(required=True)
    group.add_argument('--enable', action='store_true')
    group.add_argument('--disable', action='store_true')

    p_uninstall = mac_sub.add_parser('uninstall', help='卸载 LaunchAgent 注册并保留本地数据库、队列与日志')
    add_common(p_uninstall, with_plist=True, with_dry_run=True)
    p_uninstall.add_argument('--wrapper-path', help='额外清理的独立启动脚本路径（不可在状态/日志目录内）')

    p_doctor = mac_sub.add_parser('doctor', help='执行脱敏环境、读取器、凭据与连接诊断')
    add_common(p_doctor, with_plist=True)
    p_doctor.add_argument('--reader', help='显式指定 rion-wechat-cli 可执行文件路径')
    p_doctor.add_argument('--live-reader-probe', action='store_true', help='执行 rion-wechat-cli doctor 实时探测')
    p_doctor.add_argument('--check-cloud', action='store_true', help='检查云端 HTTPS/CA 与会话连通性')
    p_doctor.add_argument('--url', help='可选云端 HTTPS 地址（覆盖 cloud.json）')
    p_doctor.add_argument('--ca-file', help='可选 CA 证书路径（覆盖 cloud.json）')


def _resolve_cli_paths(args) -> tuple[str, Path, Path | None]:
    profile = args.sub_profile or args.mac_profile or 'default'
    valid_profile = validate_profile(profile)
    candidates = []
    for raw in (getattr(args, 'state_dir', None), getattr(args, 'mac_state_dir', None), getattr(args, 'sub_state_dir', None)):
        if raw:
            candidates.append(normalize_abs_no_symlink(raw, reject_root=True))
    if len({str(p) for p in candidates}) > 1:
        raise CollectionError('configuration', '命令行提供了多个不一致的 --state-dir 参数')
    state_dir = candidates[0] if candidates else default_state_dir(valid_profile)
    raw_service = getattr(args, 'sub_service_dir', None) or getattr(args, 'mac_service_dir', None)
    service_dir = normalize_abs_no_symlink(raw_service, code='state_path') if raw_service else None
    return valid_profile, state_dir, service_dir


def run_mac_command(args) -> int:
    """Execute a parsed `client mac <subcommand>` action and print structured output."""
    try:
        _require_fcntl()
        cmd = args.mac_command
        # POSIX hosts can still preview plists, inspect state and run foreground fixtures.
        if (sys.platform != 'darwin' and cmd in {'install', 'start', 'stop', 'autostart', 'uninstall'}
                and not args.dry_run):
            raise CollectionError('unsupported_platform', 'LaunchAgent 管理仅支持 macOS')
        profile, state_dir, service_dir = _resolve_cli_paths(args)
        if cmd == 'run':
            result = run_resident_loop(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                profile_mode=args.profile_mode,
                interval_seconds=args.interval,
                max_backoff_seconds=args.max_backoff,
                prune_interval_seconds=args.prune_interval,
                defer_unsupported=args.defer_unsupported,
                local_only=args.local_only,
                max_cycles=args.max_cycles,
                ignore_stopped=args.ignore_stopped,
            )
            print(json.dumps(result, ensure_ascii=False))
            return int(result.get('exit_code', 0))
        if cmd == 'install':
            result = install_service(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                python_executable=args.python_executable,
                working_dir=args.working_dir,
                profile_mode=args.profile_mode,
                interval_seconds=args.interval,
                max_backoff_seconds=args.max_backoff,
                run_at_load=not args.no_run_at_load,
                defer_unsupported=args.defer_unsupported,
                local_only=args.local_only,
                wrapper_path=args.wrapper_path,
                start=args.start,
                dry_run=args.dry_run,
            )
        elif cmd == 'start':
            result = start_service(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                dry_run=args.dry_run,
            )
        elif cmd == 'stop':
            result = stop_service(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                dry_run=args.dry_run,
                wait_seconds=args.wait_seconds,
            )
        elif cmd == 'status':
            result = service_status(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
            )
        elif cmd == 'autostart':
            result = set_autostart(
                state_dir,
                enabled=bool(args.enable),
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                dry_run=args.dry_run,
            )
        elif cmd == 'uninstall':
            result = uninstall_service(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                wrapper_path=args.wrapper_path,
                dry_run=args.dry_run,
            )
        elif cmd == 'doctor':
            result = run_doctor(
                state_dir,
                profile=profile,
                service_dir=service_dir,
                plist_dir=args.plist_dir,
                reader=args.reader,
                live_reader_probe=args.live_reader_probe,
                check_cloud=args.check_cloud,
                cloud_url=args.url,
                ca_file=args.ca_file,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(format_doctor_human(result))
            return 0 if result.get('ok') else 1
        else:
            raise CollectionError('configuration', f'未知 mac 子命令: {cmd}')

        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get('ok', True) else 1
    except (CollectionError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        code = exc.code if isinstance(exc, CollectionError) else 'mac_service_error'
        message = str(exc) if isinstance(exc, CollectionError) else 'Mac 服务操作失败，请检查路径、权限与参数'
        print(json.dumps({'ok': False, 'error': {'code': code, 'message': message}}, ensure_ascii=False))
        return 1
