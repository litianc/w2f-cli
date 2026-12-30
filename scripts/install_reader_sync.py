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


EXTENSIONS = (
    'snapshot_io', 'poll_guard', 'shard_hints', 'reader_sync', 'forward_records',
    'reader_voice', 'reader_images', 'reader_forward', 'reader_files', 'file_messages',
    'readerd', 'reader_media', 'reader_stats', 'readerd_client', 'shard_router', 'kqueue_watch',
)

# Review upstream credential and decoding seams alongside Snapshot/connect.
PINNED = {
    '__init__': 'dbbafb9a96cb90e4842e0976c2e88eca0354b433e74618134f3ad1197fc6c9c6',
    'key_spec_for': '6873795d4432af79cca91d0c87db0993ed5a5286346b9ff252e9238c8d271f7c',
    'validated_key_spec': '2d93f6ffc2d5bb12aa9da51ec5e8b79cd80a34e320289e1114d17b74cddfab26',
    'contact_index': '84e61efc9e5ee02cb414051957053577c31c0a509f014cc86bd7b068fdb8181b',
    'sqlcipher_driver': '2789a4fc4c8aecdbd0bb267681716d51f9aca10e12b005dc0c08b62d5496e874',
    'json_safe': 'd043a1babad5cf6d83bd510f3873e9eb683c6dd61df5bf6ba93855ece82d49aa',
    'time_iso': '27638b5597810085b13cb7bc9ec5515368559894f1542f8debbcfc564215d0a2',
    'message_kind': '8749ba3b91330cd4b0371a892b9ade52e7ba76d8c1a601bb9838167b0a2c77d8',
    'visible_message_content': '5236c7e0305aa18b5d5d39ce33e00ca337bab7316bf275b5b846a716448269c3',
    'message_table': 'b5ebbf0ee53904066a2538bd8b37c7407136c4fb775aff22882478e5e2913669',
    'message_projection': 'cb73e84654bada7d00cfec8126fd413ccc7e99b38ca72a08d5e14ec64b8a8dd7',
    'decode_message_content': '90db984379c5d5391af36dadee0ac9e7ddff7b18e3546bf60e245ec8e118d452',
}


def check_readerd(text, tree, database):
    # New RPCs call the upstream resource helpers. Reject ambiguous entry
    # points and direct SQLite access outside DatabaseSet.connect.
    for name, arity in (('resolve_username', 2), ('hardlink_resources', 5)):
        functions = [n for n in tree.body if getattr(n, 'name', None) == name]
        if len(functions) != 1 or not isinstance(functions[0], ast.FunctionDef):
            raise RuntimeError('Reader media signature changed')
        fn = functions[0]
        if (fn.decorator_list or len(fn.args.args) != arity or fn.args.vararg
                or fn.args.kwarg or fn.args.posonlyargs or fn.args.kwonlyargs):
            raise RuntimeError('Reader media signature changed')
        calls = [n.func for n in ast.walk(fn) if isinstance(n, ast.Call)]
        db_connect = fn.args.args[0].arg + '.connect'
        if (any(isinstance(c, ast.Attribute) and c.attr == 'connect'
                and ast.unparse(c) != db_connect for c in calls)
                or (name == 'hardlink_resources' and not any(ast.unparse(c) == db_connect for c in calls))):
            raise RuntimeError('Reader media snapshot signature changed')
    for name, digest in PINNED.items():
        method = name in ('__init__', 'key_spec_for', 'validated_key_spec', 'contact_index')
        scope = database.body if method else tree.body
        matches = [n for n in scope if getattr(n, 'name', None) == name]
        if (len(matches) != 1 or not isinstance(matches[0], ast.FunctionDef)
                or [ast.unparse(d) for d in matches[0].decorator_list] != (
                    ['staticmethod'] if name == 'validated_key_spec' else [])
                or hashlib.sha256(ast.get_source_segment(text, matches[0]).encode()).hexdigest() != digest):
            raise RuntimeError('Reader daemon signature changed; review before installing')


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
    check_readerd(text, tree, blocks['DatabaseSet'])
    return text.replace(old, patched)


def install(engine):
    engine = Path(engine).expanduser()
    if engine.is_symlink():
        raise RuntimeError('Unsafe reader path')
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
    changes = {}
    for name in EXTENSIONS:
        source = sources / (name + '.py')
        target = engine.parent / source.name
        if source.is_symlink() or target.is_symlink():
            raise RuntimeError('Unsafe reader extension')
        data = source.read_bytes()
        if not data.strip():
            raise RuntimeError('Missing reader extension')
        compile(data, str(target), 'exec')
        changes[target] = data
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
