import os
from pathlib import Path
import shutil

from .tidb_connection import DEFAULT_ROOT, TiDBServer


def run_tidb_transform(
    runner, specimen_path, *, server=None, binary=None, workdir=None, jump_path=None, **options
):
    options.update(db_type="mysql", jump_path=jump_path if jump_path is not None else "")
    if server is not None:
        return runner(specimen_path, server=server, **options)
    workdir = Path(workdir or os.environ.get("TIDB_WORKDIR") or DEFAULT_ROOT / "work")
    workdir.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(workdir).free < 10 * 1024**3:
        raise RuntimeError(f"Less than 10 GiB available at {workdir}")
    with TiDBServer(binary=binary, workdir=workdir) as owned_server:
        return runner(specimen_path, server=owned_server, **options)


def validate_generated_query(connection, sql, *, mysql_call, mysql_error_number):
    from src.LoggerAdapter import LoggerManager

    plan = mysql_call(connection, "EXPLAIN " + sql, connection.execute_query)
    if plan.get("status") != "ok" and mysql_error_number(plan) in {
        1054,
        1060,
        1064,
        1111,
        1241,
        1248,
    }:
        LoggerManager.get_logger("parse_error").warning(
            "TiDB transformation rejected (errno=%s): %s; %s",
            mysql_error_number(plan),
            plan.get("error"),
            sql,
        )
        return False
    return True
