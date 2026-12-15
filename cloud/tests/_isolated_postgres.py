"""Never accept a DSN. Start a fresh cluster on a private Unix socket, without TCP."""
import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import unittest

import psycopg


def start_cluster(case):
    if os.name != "posix" or os.geteuid() == 0:
        raise unittest.SkipTest("The Unix socket PostgreSQL fixture requires a non-root account")
    if any(os.environ.get(name) for name in ("PGSERVICE", "PGHOSTADDR")):
        raise unittest.SkipTest("Unset PGHOSTADDR and PGSERVICE before isolated PostgreSQL tests")
    binary = shutil.which("initdb")
    if not binary and (spec := importlib.util.find_spec("pgserver")):
        binary = Path(spec.origin).parent / "pginstall/bin/initdb"
    if not binary or not Path(binary).is_file():
        raise unittest.SkipTest("Install PostgreSQL binaries or pgserver for isolated transaction tests")
    binaries = Path(binary).parent
    temp = tempfile.TemporaryDirectory(prefix="w2f-pg-", dir="/tmp")
    case.addClassCleanup(temp.cleanup)
    root = Path(temp.name)
    port = 20000 + secrets.randbelow(40000)

    def run(name, *args):
        subprocess.run([binaries / name, "-D", root / "data", *args], check=True,
                       env={"PATH": os.defpath, "LC_ALL": "C"}, stdout=subprocess.DEVNULL, timeout=30)

    run("initdb", "-U", "w2f", "-A", "trust", "-E", "UTF8", "--no-locale")
    run("pg_ctl", "-l", root / "postgres.log", "-o", f"-h '' -k {root} -p {port}", "-w", "start")
    case.addClassCleanup(run, "pg_ctl", "-m", "fast", "-w", "stop")
    with psycopg.connect(host=str(root), port=port, dbname="postgres", user="w2f", autocommit=True) as db:
        if Path(db.execute("SHOW data_directory").fetchone()[0]).resolve() != (root / "data").resolve():
            raise RuntimeError("Unowned PostgreSQL instance")
        db.execute("CREATE DATABASE w2f")
    return root, port
