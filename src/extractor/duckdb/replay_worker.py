import argparse
from collections import Counter
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import resource
import sys

from .runtime import load_duckdb


def canonical(value):
    if isinstance(value, dict):
        return ("dict", tuple(sorted((canonical(k), canonical(v)) for k, v in value.items())))
    if isinstance(value, (list, tuple)):
        return ("list", tuple(canonical(x) for x in value))
    if isinstance(value, float):
        return ("float", value.hex())
    if isinstance(value, Decimal):
        return ("decimal", str(value))
    return (type(value).__name__, repr(value))


def rows(conn, sql, max_rows, expect_query=False):
    cursor = conn.execute(sql)
    if expect_query and not cursor.description:
        raise ValueError("query_has_no_result_columns")
    values = cursor.fetchmany(max_rows + 1)
    if len(values) > max_rows:
        raise ValueError("result_row_limit")
    encoded = [repr(canonical(row)) for row in values]
    if sum(map(len, encoded)) > 16 * 1024**2:
        raise ValueError("result_byte_limit")
    signature = hashlib.sha256(repr(sorted(Counter(encoded).items())).encode()).hexdigest()
    types = [str(x[1]) for x in (cursor.description or [])]
    return {"bag_sha256": signature, "rows": len(values), "types": types}


def read_query(conn, sql, max_rows):
    first = rows(conn, sql, max_rows, True)
    second = rows(conn, sql, max_rows, True)
    if first != second:
        raise ValueError("repeated_query_result_changed")
    return first


def connect(duckdb, temp_dir):
    conn = duckdb.connect(
        ":memory:",
        config={
            "threads": "1",
            "memory_limit": "256MB",
            "max_temp_directory_size": "256MB",
            "temp_directory": str(temp_dir),
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    )
    conn.execute("SET enable_external_access=false")
    return conn


def replay(duckdb, obj, temp_dir, max_rows):
    with connect(duckdb, temp_dir) as conn:
        for index, sql in enumerate(obj["data_modify"]):
            try:
                rows(conn, sql, max_rows)
            except Exception as error:
                raise ValueError(f"setup[{index}]:{error}") from error
        conn.commit()
        return [read_query(conn, sql, max_rows) for sql in obj["data_retrieve_list"]]


def run(duckdb, request, temp_dir):
    max_rows = request["max_rows"]
    if request.get("chain") is not None:
        chain = request["chain"]
        with connect(duckdb, temp_dir) as conn:
            for obj in chain:
                for index, sql in enumerate(obj["data_modify"]):
                    try:
                        rows(conn, sql, max_rows)
                    except Exception as error:
                        raise ValueError(
                            f'chain_setup:{obj["file_name"]}[{index}]:{error}'
                        ) from error
                conn.commit()
            signatures = []
            for obj in chain:
                for query in obj["data_retrieve_list"]:
                    actual = read_query(conn, query, max_rows)
                    isolated = replay(duckdb, obj, temp_dir / "isolated", max_rows)[0]
                    if actual != isolated:
                        raise ValueError(f'chain_changed_result:{obj["file_name"]}')
                    signatures.append(actual)
        return {"status": "ok", "queries": len(signatures)}
    signatures = replay(duckdb, request["specimen"], temp_dir, max_rows)
    parity = False
    if request.get("original") is not None:
        before = replay(duckdb, request["original"], temp_dir, max_rows)
        if signatures != before:
            raise ValueError("identifier_rewrite_changed_result")
        parity = True
    return {"status": "ok", "results": signatures, "native_original_parity": parity}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--temp-dir", required=True)
    args = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    duckdb = load_duckdb()
    for line in sys.stdin:
        try:
            result = run(duckdb, json.loads(line), Path(args.temp_dir))
        except Exception as error:
            result = {"status": "rejected", "reason": f"{type(error).__name__}:{error}"[:1600]}
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
