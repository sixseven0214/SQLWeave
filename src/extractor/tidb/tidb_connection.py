import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time

import pymysql

DEFAULT_ROOT = Path(os.environ.get("TIDB_ROOT", "tidb-work"))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TiDBServer:
    def __init__(self, binary=None, workdir=None):
        executable = binary or os.environ.get("TIDB_BINARY") or shutil.which("tidb-server")
        if not executable:
            raise ValueError("Pass --tidb-binary or install tidb-server on PATH")
        self.binary = Path(executable).resolve()
        self.workdir = Path(
            workdir or os.environ.get("TIDB_WORKDIR") or DEFAULT_ROOT / "work"
        ).resolve()
        self.backend = "tidb"
        self.proc = None
        self.root = None

    def connect(self, timeout=8, database=None):
        return pymysql.connect(
            host="127.0.0.1",
            port=self.port,
            user="root",
            password="",
            database=database,
            autocommit=True,
            charset="utf8mb4",
            connect_timeout=3,
            read_timeout=timeout,
            write_timeout=timeout,
            local_infile=False,
        )

    def __enter__(self):
        if not self.binary.is_file():
            raise FileNotFoundError(self.binary)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="tidb_", dir=self.workdir))
        self.socket_path = self.root / "tidb.sock"
        self.errlog = self.root / "tidb.log"
        self.port, self.status_port = free_port(), free_port()
        while self.status_port == self.port:
            self.status_port = free_port()
        config = self.root / "tidb.toml"
        config.write_text('[log]\nlevel = "warn"\n[log.file]\nmax-size = 32\nmax-backups = 2\n')
        self.output = (self.root / "console.log").open("w")
        try:
            self.proc = subprocess.Popen(
                [
                    str(self.binary),
                    "--store=unistore",
                    "--host=127.0.0.1",
                    f"-P={self.port}",
                    "--status-host=127.0.0.1",
                    f"--status={self.status_port}",
                    f'--socket={self.root / "tidb.sock"}',
                    f'--temp-dir={self.root / "tmp"}',
                    f'--path={self.root / "data"}',
                    f"--config={config}",
                    f'--log-file={self.root / "tidb.log"}',
                    f'--log-slow-query={self.root / "slow.log"}',
                ],
                cwd=self.root,
                stdout=self.output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError((self.root / "console.log").read_text()[-4000:])
                try:
                    with self.connect() as conn, conn.cursor() as cur:
                        cur.execute("SELECT tidb_version()")
                        self.version = cur.fetchone()[0]
                    return self
                except pymysql.Error:
                    time.sleep(0.2)
            raise TimeoutError(f"TiDB startup timed out; logs: {self.root}")
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=5)
        if getattr(self, "output", None):
            self.output.close()
