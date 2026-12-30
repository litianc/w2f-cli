"""Write the opt-in macOS reader shim without invoking WeChat or changing defaults."""
import argparse
import os
from pathlib import Path
import shlex
import sys
import tempfile


def main():
    adapter = Path(__file__).resolve().parents[1] / "integrations" / "wx_cli_reader.py"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=adapter.with_suffix(".sh"))
    target = parser.parse_args().output.absolute()
    # Preserve virtualenv symlinks and keep both executable paths single argv entries.
    header = "#!/bin/sh\n# w2f wx-cli reader\n"
    body = header + "exec " + shlex.join([sys.executable, "-B", str(adapter)]) + ' "$@"\n'
    if not adapter.is_file() or target.is_symlink() or (
            target.exists() and not target.read_bytes().startswith(header.encode())):
        parser.error("缺少适配器或目标不是本安装器生成的垫片")
    with tempfile.NamedTemporaryFile("w", dir=target.parent, encoding="utf-8",
                                     newline="\n", delete=False) as stream:
        path = Path(stream.name)
        stream.write(body)
    try:
        path.chmod(0o700)
        os.replace(path, target)
    finally:
        path.unlink(missing_ok=True)
    print(target)


if __name__ == "__main__":
    main()
