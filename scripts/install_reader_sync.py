"""Install versioned read-only extensions with backups and rollback.

Usage: python scripts/install_reader_sync.py /path/to/rion_wechat_reader.py
Stop reader consumers before installation. No WeChat data is modified.
"""
import argparse
import ast
import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path


def _atomic_write(path, content):
    fd, name = tempfile.mkstemp(prefix='.w2f-install-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as handle:
            handle.write(content)
        if path.exists():shutil.copymode(path,name)
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def bind_snapshot(text, engine):
    """Pin both upstream blocks. Reject unknown or partly patched readers."""
    tree = ast.parse(text)
    blocks = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    if not {'DatabaseSet', 'Snapshot'} & blocks.keys() and engine.name != 'rion_wechat_reader.py':
        return text  # dispatch-only adapters have no snapshot hook
    if not {'DatabaseSet', 'Snapshot'} <= blocks.keys():
        raise RuntimeError('Reader snapshot layout changed')
    methods = [n for n in blocks['DatabaseSet'].body if isinstance(n, ast.FunctionDef) and n.name == 'connect']
    if len(methods) != 1 or [ast.unparse(d) for d in methods[0].decorator_list] != ['contextlib.contextmanager']:
        raise RuntimeError('Reader connect signature changed')
    old = ast.get_source_segment(text, methods[0])
    hooks = [
        ('with Snapshot(source) as snapshot:',
         'from snapshot_io import configure, provider\n        with provider(source, Snapshot, ReaderError) as snapshot:'),
        ('snapshot.resolve().as_uri() + "?mode=ro"',
         'snapshot.resolve().as_uri() + ("?mode=rw" if sys.platform == "darwin" else "?mode=ro")'),
        ('conn.execute("PRAGMA query_only=ON")',
         'configure(conn) if sys.platform == "darwin" else conn.execute("PRAGMA query_only=ON")'),
    ]
    original = old
    for before, after in hooks:
        original = original.replace(after, before)
    patched = original
    for before, after in hooks:
        patched = patched.replace(before, after)
    def digest(code):
        return hashlib.sha256(code.encode()).hexdigest()
    if (old not in (original, patched) or text.count(old) != 1
            or digest(ast.get_source_segment(text, blocks['Snapshot'])) != '77f85de5091ff24c725e71effb3865559c606e0bb6f5ddb1fe629bdc3f31218e'
            or digest(original) != 'dc46c50577c119b64fc485081fe1efd1644e814380d6be31f9b638f3332d6041'):
        raise RuntimeError('Reader snapshot signature changed; review before installing')
    return text.replace(old, patched)


def install(engine):
    engine = Path(engine).expanduser()
    text = bind_snapshot(engine.read_text(encoding='utf-8'), engine)
    if 'from reader_sync import read_page' not in text:
        replacements = {
            '    sub = parser.add_subparsers(dest="command", required=True)':
            '    sub = parser.add_subparsers(dest="command", required=True)\n    from reader_sync import register\n    register(sub)',
            '            if command == "status":':
            '            if command == "sync-page":\n                from reader_sync import read_page\n                emit(command, read_page(sys.modules[__name__], db, args), args.pretty)\n            elif command == "status":',
        }
        for old,new in replacements.items():
            if text.count(old)!=1:raise RuntimeError('Reader layout changed; review before installing')
            text=text.replace(old,new)
    extensions = {
        'from reader_files import read_file':('file-resource',
            '                from reader_files import read_file\n'
            '                emit(command, read_file(sys.modules[__name__], db, args), args.pretty)\n'),
        'from reader_forward import read_forward':('forward-resource',
            '                from reader_forward import read_forward\n'
            '                emit(command, read_forward(sys.modules[__name__], db, args), args.pretty)\n'),
        'from reader_images import read_images':('image-resource',
            '                from reader_images import read_images\n'
            '                emit(command, read_images(sys.modules[__name__], db, args), args.pretty)\n'),
        'from reader_voice import read_voice':('voice-resource',
            '                from reader_voice import read_voice\n'
            '                emit(command, read_voice(sys.modules[__name__], db, args), args.pretty)\n'),
        'from reader_sync import watch_changes':('watch-changes',
            '                from reader_sync import watch_changes\n'
            '                watch_changes(db,args)\n'),
    }
    for marker,(command,body) in extensions.items():
        if marker not in text:
            old='            elif command == "status":'
            if text.count(old)!=1:raise RuntimeError('Reader dispatch changed; review before installing')
            text=text.replace(old,f'            elif command == "{command}":\n'+body+old)
    compile(text,str(engine),'exec')
    sources=Path(__file__).resolve().parents[1]/'integrations'
    changes={engine.parent/name:(sources/name).read_bytes() for name in ('snapshot_io.py','poll_guard.py','shard_hints.py','reader_sync.py','forward_records.py','reader_voice.py','reader_images.py','reader_forward.py','reader_files.py','file_messages.py')}
    changes[engine]=text.encode('utf-8')
    changes={path:data for path,data in changes.items() if not path.exists() or path.read_bytes()!=data}
    if not changes:return
    for path,data in changes.items():compile(data,str(path),'exec')
    backup=engine.parent/'w2f-extension-backups'/str(time.time_ns());backup.mkdir(parents=True,mode=0o700)
    existed={path:path.exists() for path in changes}
    for path in changes:
        if existed[path]:shutil.copy2(path,backup/path.name)
    installed=[]
    try:
        for path,data in changes.items():
            _atomic_write(path,data);installed.append(path)
    except Exception:
        for path in reversed(installed):
            if existed[path]:shutil.copy2(backup/path.name,path)
            else:path.unlink(missing_ok=True)
        raise


if __name__ == '__main__':
    p=argparse.ArgumentParser();p.add_argument('engine');install(p.parse_args().engine)
