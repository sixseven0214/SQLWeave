import os
from pathlib import Path
import shutil

from .mariadb_connection import MariaDBServer


def run_mariadb_transform(
    runner, specimen_path, *, server=None, basedir=None, workdir=None, jump_path=None, **options
):
    options.update(db_type="mysql", jump_path=jump_path if jump_path is not None else "")
    if server is not None:
        return runner(specimen_path, server=server, **options)
    basedir = basedir or os.environ.get("MARIADB_BASEDIR")
    if not basedir:
        raise ValueError(
            "Set mariadb_basedir or MARIADB_BASEDIR to the MariaDB binary distribution."
        )
    workdir = workdir or os.environ.get("MARIADB_WORKDIR")
    if workdir:
        Path(workdir).mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(workdir).free < 10 * 1024**3:
            raise RuntimeError(f"Less than 10 GiB available at {workdir}")
    with MariaDBServer(basedir, workdir=workdir) as owned_server:
        return runner(specimen_path, server=owned_server, **options)
