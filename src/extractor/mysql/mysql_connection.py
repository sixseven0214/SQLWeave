import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pymysql


class MySQLConnectionLost(RuntimeError):
    pass


class MySQLServer:
    def __init__(self, build_dir: str, keep_tmp: bool = False):
        self.build_dir = Path(build_dir).resolve()
        self.bin_dir = self.build_dir / "runtime_output_directory"
        if not (self.bin_dir / "mysqld").is_file():
            self.bin_dir = self.build_dir / "bin"
        self.mysqld = self.bin_dir / "mysqld"
        if not self.mysqld.is_file():
            raise FileNotFoundError(f"MySQL server binary missing under {self.build_dir}")

        self.tmpdir = Path(tempfile.mkdtemp(prefix="mysql_server_"))
        self.datadir = self.tmpdir / "data"
        self.socket_path = self.tmpdir / "mysql.sock"
        self.pid_file = self.tmpdir / "mysqld.pid"
        self.errlog = self.tmpdir / "mysqld.err"

        self.proc = None
        self.keep_tmp = keep_tmp

    def start(self):
        if self.is_alive():
            return

        if not self._datadir_initialized():
            self._initialize_datadir()

        self._start_mysqld()
        self._wait_until_ready()

    def is_alive(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return True

        if self.socket_path.exists():
            try:
                conn = pymysql.connect(
                    unix_socket=str(self.socket_path),
                    user="root",
                    password="",
                    autocommit=True,
                    connect_timeout=1,
                )
                conn.close()
                return True
            except Exception:
                return False

        return False

    def restart_server(self):
        self.stop()
        self.start()

    def _datadir_initialized(self) -> bool:
        mysql_dir = self.datadir / "mysql"

        if mysql_dir.exists():
            return True

        return False

    def _initialize_datadir(self):
        self.datadir.mkdir(parents=True, exist_ok=True)

        cmd = [
            str(self.mysqld),
            "--no-defaults",
            "--initialize-insecure",
            f"--datadir={self.datadir}",
            f"--basedir={self.build_dir}",
            f"--log-error={self.errlog}",
        ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        if result.returncode != 0:
            raise RuntimeError(result.stderr)

    def _start_mysqld(self):
        cmd = [
            str(self.mysqld),
            "--no-defaults",
            f"--datadir={self.datadir}",
            f"--basedir={self.build_dir}",
            f"--socket={self.socket_path}",
            f"--pid-file={self.pid_file}",
            f"--log-error={self.errlog}",
            "--skip-networking",
            "--mysqlx=OFF",
            "--skip-grant-tables",
            "--default-storage-engine=InnoDB",
            "--secure-file-priv=NULL",
            "--local-infile=0",
        ]

        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )

    def _wait_until_ready(self, timeout: int = 60):
        start = time.time()

        while time.time() - start < timeout:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(
                    f"mysqld exited early\n" f"{self.errlog.read_text(errors='ignore')}"
                )

            if self.socket_path.exists():
                try:
                    conn = pymysql.connect(
                        unix_socket=str(self.socket_path),
                        user="root",
                        password="",
                        autocommit=True,
                    )
                    conn.close()
                    return
                except Exception:
                    pass

            time.sleep(0.5)

        raise RuntimeError(f"mysqld not ready\n{self.errlog.read_text(errors='ignore')}")

    def stop(self):
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.proc.wait(timeout=5)
            self.proc = None

        if not self.keep_tmp:
            shutil.rmtree(self.tmpdir, ignore_errors=True)


class MySQLConnection:
    def __init__(self, server: MySQLServer, query_timeout: int = 10):
        self.server = server
        self.query_timeout = query_timeout
        self.conn = None

    def get_type():
        return "mysql"

    def commit(self):
        if self.conn is not None:
            self.conn.commit()

    def connect(self):
        self.conn = pymysql.connect(
            unix_socket=str(self.server.socket_path),
            user="root",
            password="",
            autocommit=True,
            charset="utf8mb4",
            local_infile=False,
            read_timeout=self.query_timeout,
            write_timeout=self.query_timeout,
        )

    def execute_query(self, sql: str):
        if self.conn is None or not self.conn.open:
            raise MySQLConnectionLost(f"Connection is closed; abort current file. SQL: {sql}")
        try:
            with self.conn.cursor() as cursor:
                cursor.execute(sql)

                rows = []
                columns = []

                if cursor.description is not None:
                    columns = [desc[0] for desc in cursor.description]
                    rows = cursor.fetchall()

                return {
                    "status": "ok",
                    "sql": sql,
                    "result": rows,
                    "column_names": columns,
                    "rowcount": cursor.rowcount,
                }

        except Exception as e:
            if (
                isinstance(e, pymysql.err.InterfaceError)
                or (
                    isinstance(e, pymysql.err.OperationalError)
                    and e.args
                    and e.args[0] in {2006, 2013, 2055}
                )
                or not self.conn.open
            ):
                raise MySQLConnectionLost(
                    f"Connection lost; abort current file. SQL: {sql}; error: {e}"
                ) from e
            return {
                "status": "error",
                "sql": sql,
                "error_type": type(e).__name__,
                "error": str(e),
            }

    def execute_query_and_get_column_names_without_timeout(self, sql: str, timeout_sec=5):
        return self.execute_query(sql)

    def execute_query_without_logger(self, sql: str):
        return self.execute_query(sql)

    def execute_query_and_catch_error(self, query):
        try:
            with self.conn.cursor() as cursor:
                cursor.execute(query)
                return cursor.fetchall()
        except Exception as e:
            raise

    def reset_db(self):
        for sql in ("DROP DATABASE IF EXISTS test", "CREATE DATABASE test", "USE test"):
            result = self.execute_query(sql)
            if result["status"] != "ok":
                raise RuntimeError(f"Database reset failed: {sql}: {result['error']}")

    def close(self):
        if self.conn is not None:
            conn = self.conn
            self.conn = None
            if conn.open:
                conn.close()
