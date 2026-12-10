import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

import pymysql


class MariaDBServer:
    def __init__(self, basedir, *, workdir=None, keep_tmp=False):
        self.basedir = Path(basedir).resolve()
        self.mariadbd = self.basedir / "bin" / "mariadbd"
        self.install_db = self.basedir / "scripts" / "mariadb-install-db"
        if not self.mariadbd.is_file() or not self.install_db.is_file():
            raise FileNotFoundError(f"MariaDB binaries missing under {self.basedir}")
        parent = Path(workdir or os.environ.get("MARIADB_WORKDIR", tempfile.gettempdir()))
        parent.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="maria_", dir=parent))
        self.datadir = self.root / "data"
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        self.socket_path = self.root / "m.sock"
        self.pid_file = self.root / "m.pid"
        self.errlog = self.root / "m.err"
        self.proc = None
        self.keep_tmp = keep_tmp

    def start(self, timeout=60):
        if self.proc is not None and self.proc.poll() is None:
            return
        if not (self.datadir / "mysql").exists():
            result = subprocess.run(
                [
                    str(self.install_db),
                    "--no-defaults",
                    f"--basedir={self.basedir}",
                    f"--datadir={self.datadir}",
                    "--auth-root-authentication-method=normal",
                    "--skip-test-db",
                    f"--tmpdir={self.tmpdir}",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode:
                raise RuntimeError(
                    f"MariaDB initialization failed:\n{result.stdout}\n{result.stderr}"
                )
        command = [
            str(self.mariadbd),
            "--no-defaults",
            f"--basedir={self.basedir}",
            f"--datadir={self.datadir}",
            f"--socket={self.socket_path}",
            f"--pid-file={self.pid_file}",
            f"--log-error={self.errlog}",
            f"--tmpdir={self.tmpdir}",
            "--skip-networking",
            "--skip-grant-tables",
            f"--secure-file-priv={self.tmpdir}",
            "--local-infile=0",
        ]
        self.proc = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"MariaDB exited: {self._error_text()}")
            if self.socket_path.exists():
                try:
                    with self.connect(connect_timeout=1):
                        return
                except pymysql.Error:
                    pass
            time.sleep(0.1)
        raise TimeoutError(f"MariaDB not ready: {self._error_text()}")

    def connect(self, *, connect_timeout=5, read_timeout=10):
        return pymysql.connect(
            unix_socket=str(self.socket_path),
            user="root",
            password="",
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            write_timeout=read_timeout,
            local_infile=False,
        )

    def _error_text(self):
        return (
            self.errlog.read_text(errors="replace")[-8000:]
            if self.errlog.exists()
            else "no error log"
        )

    def stop(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait(timeout=5)
            self.proc = None
        if not self.keep_tmp:
            shutil.rmtree(self.root)

    def __enter__(self):
        try:
            self.start()
        except Exception:
            self.stop()
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.stop()
