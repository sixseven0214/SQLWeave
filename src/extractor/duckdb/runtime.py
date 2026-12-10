import os
from pathlib import Path
import sys
from functools import lru_cache
from importlib.util import find_spec

DEFAULT_ROOT = Path(os.environ.get("DUCKDB_ROOT", "duckdb-work"))


def runtime_python_path(location=None):
    selected = location if location is not None else os.environ.get("DUCKDB_PYTHON")
    if selected:
        directory = Path(selected).resolve()
        if not (directory / "duckdb" / "__init__.py").is_file():
            raise ValueError(f"DuckDB package missing under {directory}")
        return directory
    spec = find_spec("duckdb")
    if spec is None or not spec.origin:
        raise RuntimeError(
            "Install the duckdb package or set DUCKDB_PYTHON to its parent directory"
        )
    return Path(spec.origin).resolve().parent.parent


def _add_runtime_path(location=None):
    location = runtime_python_path(location)
    path = str(location)
    if path in sys.path:
        sys.path.remove(path)
    sys.path.insert(0, path)
    return location


def load_pytz(location=None):
    _add_runtime_path(location)
    try:
        import pytz
    except ImportError as error:
        raise RuntimeError("Install pytz to decode DuckDB timestamp results") from error
    return pytz


def load_duckdb(location=None):
    location = _add_runtime_path(location)
    try:
        import duckdb
    except ImportError as error:
        raise RuntimeError(f"Could not import the DuckDB package at {location}") from error
    if not Path(duckdb.__file__).resolve().is_relative_to(location):
        raise RuntimeError("Another DuckDB build is already imported; start a fresh Python process")
    return duckdb


@lru_cache(maxsize=1)
def static_extensions():
    with load_duckdb().connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    ) as conn:
        return frozenset(
            row[0]
            for row in conn.execute(
                "SELECT extension_name FROM duckdb_extensions() WHERE loaded AND install_mode='STATICALLY_LINKED'"
            ).fetchall()
        )
