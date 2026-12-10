import argparse
import os
from pathlib import Path
import pickle
import resource
import select
import struct
import subprocess
import sys
import tempfile
import time

from .runtime import DEFAULT_ROOT, load_duckdb, load_pytz, runtime_python_path

MAX_PACKET = 32 * 1024**2


class DuckDBSessionLost(RuntimeError):
    def __init__(self, message, sql=None):
        super().__init__(message)
        self.sql = sql


class DuckDBExecutionError(RuntimeError):
    def __init__(self, result, sql=None):
        super().__init__(result.get("error", result["status"]))
        self.result, self.sql = result, sql


def send(stream, value):
    payload = pickle.dumps(value, protocol=5)
    if len(payload) > MAX_PACKET:
        raise ValueError("DuckDB IPC response exceeds 32 MiB")
    stream.write(struct.pack("!I", len(payload)))
    stream.write(payload)
    stream.flush()


class DuckDBEngine:
    backend = "duckdb"

    def __init__(self, workdir=None, timeout=5, max_rows=10000, *, python_path=None):
        self.workdir = Path(workdir or os.environ.get("DUCKDB_WORKDIR") or DEFAULT_ROOT / "work")
        self.timeout, self.max_rows = float(timeout), int(max_rows)
        self.python_path = runtime_python_path(python_path)
        if self.timeout <= 0 or self.max_rows <= 0:
            raise ValueError("DuckDB timeout and max_rows must be positive")

    def connect(self):
        return DuckDBConnection(self)


class DuckDBConnection:
    def __init__(self, engine=None, *, workdir=None, timeout=5, max_rows=10000):
        engine = engine or DuckDBEngine(workdir, timeout, max_rows)
        self.timeout, self.max_rows = engine.timeout, engine.max_rows
        load_pytz(engine.python_path)
        engine.workdir.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix="transform_", dir=engine.workdir)
        self.root = Path(self.tmp.name)
        self.stderr = (self.root / "worker.stderr.log").open("wb")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                __package__ + ".duckdb_connection",
                "--worker",
                "--temp-dir",
                str(self.root),
                "--max-rows",
                str(self.max_rows),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "DUCKDB_PYTHON": str(engine.python_path),
            },
        )
        self.closed = False
        try:
            ready = self._receive(time.monotonic() + max(10, self.timeout))
            if ready.get("status") != "ready":
                raise RuntimeError(ready)
            self.version = ready["version"]
            self.runtime = ready["runtime"]
            engine.last_runtime = dict(self.runtime)
        except BaseException as error:
            detail = (self.root / "worker.stderr.log").read_text(errors="replace")[-16000:]
            self.close()
            if not isinstance(error, Exception):
                raise
            raise DuckDBSessionLost(f"DuckDB startup failed: {error}; {detail}") from error

    def _read(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.proc.stdout], [], [], remaining)[0]:
                raise TimeoutError("DuckDB query exceeded wall-clock deadline")
            part = os.read(self.proc.stdout.fileno(), size - len(data))
            if not part:
                raise EOFError("DuckDB worker exited")
            data.extend(part)
        return data

    def _receive(self, deadline):
        size = struct.unpack("!I", self._read(4, deadline))[0]
        if size > MAX_PACKET:
            raise ValueError("DuckDB IPC response too large")
        return pickle.loads(self._read(size, deadline))

    def _call(self, operation, sql=None):
        if self.closed:
            raise DuckDBSessionLost("DuckDB session is closed", sql)
        try:
            deadline = time.monotonic() + self.timeout
            send(self.proc.stdin, {"op": operation, "sql": sql})
            result = self._receive(deadline)
        except (
            OSError,
            EOFError,
            TimeoutError,
            ValueError,
            ImportError,
            pickle.UnpicklingError,
        ) as error:
            detail = (self.root / "worker.stderr.log").read_text(errors="replace")[-16000:]
            self.close()
            failure = DuckDBSessionLost(str(error), sql)
            failure.stderr_text = detail
            raise failure from error
        if result.get("status") == "session_lost":
            self.close()
            raise DuckDBSessionLost(result["error"], sql)
        return result

    def execute_query(self, sql):
        return self._call("execute", sql)

    def execute_query_without_timeout(self, sql, timeout_sec=None):
        return self.execute_query(sql)

    def execute_query_and_get_column_names_without_timeout(self, sql, timeout_sec=None):
        return self.execute_query(sql)

    def execute_query_and_catch_error(self, sql):
        result = self.execute_query(sql)
        if result["status"] != "ok":
            raise DuckDBExecutionError(result, sql)
        return result["result"]

    def commit(self):
        result = self._call("commit")
        if result["status"] != "ok":
            raise DuckDBExecutionError(result, "COMMIT")

    def close(self):
        if getattr(self, "closed", True):
            return
        self.closed = True
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.stderr):
            try:
                stream.close()
            except OSError:
                pass
        self.tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def worker(root, max_rows):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    duckdb = load_duckdb()
    conn = duckdb.connect(
        ":memory:",
        config={
            "threads": "1",
            "memory_limit": "1GB",
            "max_temp_directory_size": "512MB",
            "temp_directory": str(root / "spill"),
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    )
    conn.execute("SET enable_external_access=false")
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer
    version = conn.execute("PRAGMA version").fetchone()
    send(
        outgoing,
        {
            "status": "ready",
            "version": duckdb.__version__,
            "runtime": {
                "package_version": duckdb.__version__,
                "library_version": version[0],
                "source_id": version[1],
                "codename": version[2],
                "python_path": str(Path(duckdb.__file__).parent.parent),
            },
        },
    )
    try:
        while header := incoming.read(4):
            size = struct.unpack("!I", header)[0]
            if size > MAX_PACKET:
                raise ValueError("request too large")
            request = pickle.loads(incoming.read(size))
            try:
                if request["op"] == "commit":
                    conn.commit()
                    result = {"status": "ok", "result": [], "column_names": [], "column_types": []}
                else:
                    cursor = conn.execute(request["sql"])
                    columns = list(cursor.description or [])
                    rows = cursor.fetchmany(max_rows + 1)
                    result = (
                        {"status": "resource_limit", "error": f"result exceeds {max_rows} rows"}
                        if len(rows) > max_rows
                        else {
                            "status": "ok",
                            "result": rows,
                            "column_names": [c[0] for c in columns],
                            "column_types": [str(c[1]) for c in columns],
                        }
                    )
                send(outgoing, result)
            except (duckdb.InternalException, duckdb.FatalException) as error:
                send(
                    outgoing,
                    {
                        "status": "session_lost",
                        "error": str(error),
                        "error_type": type(error).__name__,
                    },
                )
                return
            except duckdb.Error as error:
                send(
                    outgoing,
                    {"status": "error", "error": str(error), "error_type": type(error).__name__},
                )
            except (TypeError, ValueError, OverflowError, NotImplementedError) as error:
                send(
                    outgoing,
                    {
                        "status": "unsupported_result",
                        "error": str(error),
                        "error_type": type(error).__name__,
                    },
                )
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the DuckDB session worker.")
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--temp-dir", type=Path, required=True)
    parser.add_argument("--max-rows", type=int, required=True)
    args = parser.parse_args()
    worker(args.temp_dir, args.max_rows)
