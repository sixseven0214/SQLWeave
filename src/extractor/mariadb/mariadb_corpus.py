import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import time

import pymysql
import sqlglot
from sqlglot import exp

from .mariadb_connection import MariaDBServer
from src.extractor.mysql.mtr_process import stop_process_group


_LOG_ENTRY = re.compile(
    r"^\s*(?:(?:\d{6}\s+\d\d:\d\d:\d\d)\s+)?(\d+)\s+"
    r"(Connect|Query|Init DB|Quit|Prepare|Execute|Close stmt|Reset stmt)\s*(.*)$"
)
_UNSAFE = re.compile(
    r"^\s*(?:SET\s+(?:(?:@@\s*)?(?:GLOBAL|PERSIST|PERSIST_ONLY)\b)|"
    r"CREATE\s+(?:USER|DATABASE|SCHEMA|TABLESPACE|SERVER)|"
    r"DROP\s+(?:USER|DATABASE|SCHEMA|TABLESPACE|SERVER)|ALTER\s+(?:USER|DATABASE|SCHEMA|TABLESPACE|SERVER)|"
    r"GRANT\b|REVOKE\b|INSTALL\s+PLUGIN|UNINSTALL\s+PLUGIN|USE\b|"
    r"LOAD\s+DATA\b|FLUSH\b|RESET\b|SHUTDOWN\b|KILL\b)",
    re.I,
)
_SYSTEM_WRITE = re.compile(
    r"(?i)^\s*(?:CREATE|ALTER|DROP|TRUNCATE|INSERT|REPLACE|UPDATE|DELETE)\b"
    r"[\s\S]{0,100}?\b(?:mysql|information_schema|performance_schema|sys|mtr)\."
)
_CHAIN_SESSION_LIMIT = re.compile(
    r"(?is)^\s*SET\b.{0,500}\b(?:MAX_JOIN_SIZE|SQL_BIG_SELECTS|"
    r"SQL_SELECT_LIMIT|SQL_SAFE_UPDATES|MAX_STATEMENT_TIME)\b"
)
_UNSAFE_QUERY = re.compile(
    r"(?i)(?:\bINTO\s+(?:OUTFILE|DUMPFILE|@\w+)\b|@\w+\s*:=|"
    r"\bNEXT\s+VALUE\s+FOR\b|"
    r"\b(?:SLEEP|BENCHMARK|GET_LOCK|RELEASE_LOCK|LAST_INSERT_ID|"
    r"NEXTVAL|SETVAL|CURRVAL|RAND|UUID|NOW|SYSDATE|CURRENT_TIMESTAMP|"
    r"CURDATE|CURTIME|UTC_TIMESTAMP|FOUND_ROWS|ROW_COUNT|CONNECTION_ID)\s*\()"
)
_STATEFUL_READ = re.compile(
    r"(?i)(?:\bINTO\s+@\w+\b|@\w+\s*:=|\bNEXT\s+VALUE\s+FOR\b|"
    r"\b(?:NEXTVAL|SETVAL|GET_LOCK|RELEASE_LOCK|LAST_INSERT_ID)\s*\()"
)
_READ_PREFIX = re.compile(r"^\s*(SELECT|WITH)\b", re.I)
_OTHER_READ_PREFIX = re.compile(r"^\s*(SHOW|DESCRIBE|DESC|EXPLAIN|HELP|CHECK)\b", re.I)
_SYSTEM_SCHEMAS = {"mysql", "information_schema", "performance_schema", "sys", "mtr"}
_KEYS = (
    "data_modify",
    "data_retrieve_list",
    "data_retrieve",
    "retrieve_result",
    "result_columns",
    "result_lines",
    "result_types",
    "file_name",
)


def read_log(path):
    records, current = [], None
    with Path(path).open(errors="replace") as stream:
        for line in stream:
            match = _LOG_ENTRY.match(line.rstrip("\n"))
            if match:
                if current is not None:
                    records.append(current)
                current = {"session": match[1], "command": match[2], "sql": match[3]}
            elif current is not None:
                current["sql"] += "\n" + line.rstrip("\n")
    if current is not None:
        records.append(current)
    return records


def test_queries(records):
    sessions = {
        r["session"]
        for r in records
        if r["command"] == "Connect" and re.search(r"\bon test(?:\s|$)", r["sql"], re.I)
    }
    if len(sessions) != 1:
        raise ValueError(f"Expected one test-database session, found {len(sessions)}")
    session = next(iter(sessions))
    events = [r for r in records if r["session"] == session]
    if any(r["command"] in {"Prepare", "Execute"} for r in events):
        raise ValueError("Prepared statements need session-aware replay")
    if any(r["command"] == "Init DB" and r["sql"].strip(" `") != "test" for r in events):
        raise ValueError("Switching away from test database needs session-aware replay")
    return [r["sql"].strip() for r in events if r["command"] == "Query" and r["sql"].strip()]


def query_supported(sql):
    if not _READ_PREFIX.match(sql) or _UNSAFE_QUERY.search(sql):
        return False
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
        return isinstance(tree, exp.Query) and not isinstance(tree, exp.Command)
    except (sqlglot.ParseError, ValueError):
        return False


def suffix_sql(sql, suffix):
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
        if tree is None or isinstance(tree, exp.Command):
            raise sqlglot.ParseError("MariaDB-specific statement")
        ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        aliases = {table.alias.lower() for table in tree.find_all(exp.Table) if table.alias}
        renamed = {}
        for table in tree.find_all(exp.Table):
            name = table.name
            database = table.db
            if not name or name.lower() in ctes or name.lower() in _SYSTEM_SCHEMAS:
                continue
            if database and database.lower() in _SYSTEM_SCHEMAS:
                continue
            if database and database.lower() != "test":
                raise ValueError(f"Unsupported cross-database reference: {database}.{name}")
            if len(name) + len(suffix) + 1 > 64:
                raise ValueError(f"Table identifier too long: {name}")
            new = f"{name}_{suffix}"
            renamed[name.lower()] = new
            table.set("this", exp.to_identifier(new, quoted=table.this.args.get("quoted", False)))
        for column in tree.find_all(exp.Column):
            qualifier = column.table
            if qualifier and qualifier.lower() not in aliases and qualifier.lower() in renamed:
                column.set("table", exp.to_identifier(renamed[qualifier.lower()]))
        return tree.sql(dialect="mysql")
    except sqlglot.ParseError:
        pass
    match = re.match(
        r"(?is)^(\s*(?:(?:CREATE|ALTER|DROP)\s+(?:OR\s+REPLACE\s+)?"
        r"(?:TEMPORARY\s+)?(?:TABLE|VIEW|SEQUENCE)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?|"
        r"(?:INSERT|REPLACE)\s+INTO\s+|UPDATE\s+|DELETE\s+FROM\s+))"
        r"(`[^`]+`|[A-Za-z_][A-Za-z0-9_$]*)",
        sql,
    )
    if match:
        raw = match[2]
        name = raw.strip("`")
        if len(name) + len(suffix) + 1 > 64:
            raise ValueError(f"Table identifier too long: {name}")
        new = f"{name}_{suffix}"
        replacement = f"`{new}`" if raw.startswith("`") else new
        return sql[: match.start(2)] + replacement + sql[match.end(2) :]
    if re.match(
        r"(?is)^\s*(?:SET|BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK|SAVEPOINT|RELEASE\s+SAVEPOINT)\b",
        sql,
    ):
        return sql
    raise ValueError(f"Cannot safely rename MariaDB SQL: {sql[:100]}")


def _specimen(context, query, name):
    return dict(zip(_KEYS, (list(context), [query], query, [], 0, 0, [], name)))


def _execute(cursor, sql, max_rows):
    cursor.execute(sql)
    if cursor.description:
        for _ in range(max_rows + 1):
            if cursor.fetchone() is None:
                return
        raise ValueError(f"Result exceeds {max_rows} rows")


def verify(server, context, query, *, timeout=8, max_rows=10000):
    admin = server.connect(read_timeout=timeout)
    try:
        with admin.cursor() as cursor:
            cursor.execute("DROP DATABASE IF EXISTS test")
            cursor.execute("CREATE DATABASE test")
    finally:
        admin.close()
    connection = server.connect(read_timeout=timeout)
    try:
        with connection.cursor() as cursor:
            cursor.execute("USE test")
            cursor.execute(f"SET SESSION max_statement_time={int(timeout)}")
        for index, sql in enumerate(context):
            try:
                with connection.cursor(pymysql.cursors.SSCursor) as cursor:
                    _execute(cursor, sql, max_rows)
            except Exception as error:
                raise ValueError(f"setup[{index}]: {type(error).__name__}: {error}") from error
        with connection.cursor(pymysql.cursors.SSCursor) as cursor:
            cursor.execute(query)
            if cursor.description is None:
                raise ValueError("Query returned no result columns")
            for _ in range(max_rows + 1):
                if cursor.fetchone() is None:
                    return
            raise ValueError(f"Query exceeds {max_rows} rows")
    finally:
        connection.close()


def _check_context(context, max_context):
    if len(context) > max_context:
        return "context_too_long"
    if any(_CHAIN_SESSION_LIMIT.search(sql) for sql in context):
        return "chain_session_limit"
    if any(
        _UNSAFE.match(sql) or _SYSTEM_WRITE.search(sql) or _UNSAFE_QUERY.search(sql)
        for sql in context
    ):
        return "unsafe_context"
    return None


def from_mysql(path, *, max_per_file=3, max_context=200, max_total=500, candidate_offset=0):
    per_file = {}
    with Path(path).open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            obj = json.loads(line)
            name = str(obj.get("file_name") or f"unknown_{index}")
            bucket = per_file.setdefault(name, [])
            if len(bucket) >= max_per_file:
                continue
            context = obj.get("data_modify") or []
            reason = _check_context(context, max_context)
            if reason:
                yield None, {"origin": "mysql", "file": name, "index": index, "reason": reason}
                continue
            for query in obj.get("data_retrieve_list") or [obj.get("data_retrieve")]:
                if query_supported(query or ""):
                    bucket.append(
                        (
                            _specimen(context, query, f"mysql_{name}"),
                            {"origin": "mysql", "file": name, "index": index},
                        )
                    )
                    break
            else:
                yield None, {
                    "origin": "mysql",
                    "file": name,
                    "index": index,
                    "reason": "no_supported_query",
                }
    names = list(per_file)
    random.Random(42).shuffle(names)
    produced = position = 0
    for rank in range(max_per_file):
        for name in names:
            if rank < len(per_file[name]):
                if position < candidate_offset:
                    position += 1
                    continue
                yield per_file[name][rank]
                position += 1
                produced += 1
                if produced >= max_total:
                    return


def from_native(statements, test_name, *, max_per_file=30, max_context=200):
    context, count, seen = [], 0, set()
    suffix = hashlib.sha256(test_name.encode()).hexdigest()[:8]
    for index, sql in enumerate(statements):
        if re.fullmatch(r"(?is)\s*USE\s+`?test`?\s*;?\s*", sql):
            continue
        if _UNSAFE.match(sql):
            return
        if _READ_PREFIX.match(sql) and _STATEFUL_READ.search(sql):
            return
        if query_supported(sql):
            if count < max_per_file and len(context) <= max_context:
                try:
                    rewritten = suffix_sql(sql, suffix)
                except ValueError:
                    continue
                signature = (tuple(context), rewritten)
                if signature in seen:
                    continue
                seen.add(signature)
                count += 1
                yield _specimen(context, rewritten, f"mariadb_{test_name}"), {
                    "origin": "mariadb",
                    "file": test_name,
                    "index": index,
                    "source_sql": sql,
                }
        elif _READ_PREFIX.match(sql):
            if not _UNSAFE_QUERY.search(sql):
                return
        elif not _OTHER_READ_PREFIX.match(sql):
            try:
                context.append(suffix_sql(sql, suffix))
            except ValueError:
                return
        if len(context) > max_context:
            return


def _free_space(path, minimum_gb):
    path = Path(path)
    while not path.exists():
        path = path.parent
    free = shutil.disk_usage(path).free
    if free < minimum_gb * (1024**3):
        raise RuntimeError(f"Only {free / 1024**3:.1f} GiB free at {path}")


def run_native_test(test_dir, name, timeout):
    var = Path(tempfile.mkdtemp(prefix="mv", dir="/tmp"))
    tmp = Path(tempfile.mkdtemp(prefix="mt", dir="/tmp"))
    command = [
        "./mariadb-test-run.pl",
        "--parallel=1",
        "--retry=0",
        f"--vardir={var}",
        f"--tmpdir={tmp}",
        "--mysqld=--general-log=ON",
        "--mysqld=--log-output=FILE",
        name,
    ]
    output = None
    process = None
    try:
        output = tempfile.TemporaryFile(mode="w+t")
        process = subprocess.Popen(
            command, cwd=test_dir, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        )
        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"Official test timed out after {timeout}s")
        if return_code:
            output.seek(0)
            raise RuntimeError(output.read()[-4000:])
        log = var / "mysqld.1" / "mysqld.log"
        if not log.is_file():
            raise FileNotFoundError(f"MariaDB general log missing: {log}")
        return test_queries(read_log(log))
    finally:
        if process is not None:
            stop_process_group(process)
        if output is not None:
            output.close()
        shutil.rmtree(var, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def _write_corpus(candidates, server, dest, *, max_rows, timeout, max_total=None):
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    pending = dest.with_name(dest.name + ".pending")
    provenance = dest.with_name(dest.name + ".provenance.jsonl")
    report_path = dest.with_name(dest.name + ".report.json")
    summary = Counter()
    accepted_by_file = Counter()
    failures = []
    with pending.open("w", encoding="utf-8") as out, provenance.open("w", encoding="utf-8") as meta:
        for obj, origin in candidates:
            if obj is None:
                summary[origin["reason"]] += 1
                if origin["reason"].startswith("mtr_failed") and len(failures) < 500:
                    failures.append(origin)
                continue
            if max_total is not None and summary["accepted"] >= max_total:
                break
            try:
                verify(
                    server,
                    obj["data_modify"],
                    obj["data_retrieve"],
                    timeout=timeout,
                    max_rows=max_rows,
                )
            except Exception as error:
                summary["rejected"] += 1
                if len(failures) < 500:
                    failures.append({**origin, "reason": str(error)[:600]})
                continue
            out.write(json.dumps(obj, ensure_ascii=False) + "\n")
            meta.write(json.dumps(origin, ensure_ascii=False) + "\n")
            summary["accepted"] += 1
            accepted_by_file[origin["file"]] += 1
            if summary["accepted"] % 20 == 0:
                out.flush()
                meta.flush()
                print(f"Verified {summary['accepted']} MariaDB specimens", flush=True)
    os.replace(pending, dest)
    report = {
        "status": "complete",
        "summary": dict(summary),
        "accepted_by_file": dict(accepted_by_file),
        "failures": failures,
        "server_version": "11.8.9-MariaDB",
        "destination": str(dest),
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _default_tests(test_dir):
    preferred = [
        "main.count_distinct",
        "main.select_found",
        "main.select_safe",
        "main.selectivity",
        "main.json_equals",
        "main.json_normalize",
        "versioning.optimized",
        "vcol.charsets",
        "vcol.vcol_select_myisam",
    ]
    return [name for name in preferred if _test_path(test_dir, name).is_file()]


def _test_path(test_dir, name):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_][A-Za-z0-9_-]*)?", name):
        raise ValueError(f"Invalid MTR test name: {name}")
    parts = name.split(".", 1)
    if len(parts) == 1 or parts[0] == "main":
        return Path(test_dir) / "main" / f"{parts[-1]}.test"
    suite = Path(test_dir) / "suite" / parts[0]
    primary = suite / "t" / f"{parts[1]}.test"
    return primary if primary.is_file() else suite / f"{parts[1]}.test"


def merge_corpora(inputs, dest):
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    pending = dest.with_name(dest.name + ".pending")
    provenance = dest.with_name(dest.name + ".provenance.jsonl")
    meta_pending = provenance.with_name(provenance.name + ".pending")
    seen, counts = set(), Counter()
    with pending.open("w", encoding="utf-8") as out, meta_pending.open(
        "w", encoding="utf-8"
    ) as meta_out:
        for path in map(Path, inputs):
            meta_path = path.with_name(path.name + ".provenance.jsonl")
            with path.open(encoding="utf-8") as source, meta_path.open(encoding="utf-8") as meta:
                for line in source:
                    origin = meta.readline()
                    if not origin:
                        raise ValueError(f"Provenance is shorter than {path}")
                    obj = json.loads(line)
                    if not query_supported(obj["data_retrieve"]):
                        counts["unsupported_query"] += 1
                        continue
                    reason = _check_context(obj["data_modify"], 10000)
                    if reason:
                        counts[reason] += 1
                        continue
                    key = json.dumps(
                        (obj["file_name"], obj["data_modify"], obj["data_retrieve"]),
                        ensure_ascii=False,
                    )
                    if key in seen:
                        counts["duplicates"] += 1
                        continue
                    seen.add(key)
                    out.write(
                        json.dumps({field: obj[field] for field in _KEYS}, ensure_ascii=False)
                        + "\n"
                    )
                    meta_out.write(origin)
                    counts[json.loads(origin)["origin"]] += 1
                if meta.readline():
                    raise ValueError(f"Provenance is longer than {path}")
    os.replace(pending, dest)
    os.replace(meta_pending, provenance)
    report = {
        "status": "complete",
        "summary": dict(counts),
        "inputs": [str(Path(path)) for path in inputs],
        "destination": str(dest),
    }
    dest.with_name(dest.name + ".report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a MariaDB corpus from native tests or MySQL samples."
    )
    parser.add_argument("source", choices=["mysql", "native", "merge"])
    parser.add_argument("--basedir", help="MariaDB binary distribution root")
    parser.add_argument("--mysql-specimens", help="Input MySQL specimen JSONL")
    parser.add_argument("--inputs", nargs="+", help="Verified corpora to merge")
    parser.add_argument("--test-dir", help="MariaDB mariadb-test directory")
    parser.add_argument("--tests", nargs="*", help="MTR names, e.g. main.select")
    parser.add_argument("--dest", required=True)
    parser.add_argument("--max-per-file", type=int, default=3)
    parser.add_argument("--max-total", type=int, default=500)
    parser.add_argument(
        "--candidate-offset", type=int, default=0, help="Skip this many balanced MySQL candidates"
    )
    parser.add_argument("--max-context", type=int, default=200)
    parser.add_argument("--max-rows", type=int, default=10000)
    parser.add_argument("--timeout", type=int, default=8, help="SQL timeout seconds")
    parser.add_argument("--mtr-timeout", type=int, default=120)
    parser.add_argument("--min-free-gb", type=int, default=10)
    parser.add_argument("--workdir", help="Temporary MariaDB data directory parent")
    args = parser.parse_args(argv)
    if args.source == "merge":
        if not args.inputs:
            parser.error("--inputs is required for merge")
        report = merge_corpora(args.inputs, args.dest)
        print(json.dumps(report["summary"], ensure_ascii=False), flush=True)
        return
    if not args.basedir:
        parser.error("--basedir is required for mysql and native")
    _free_space(Path(args.workdir or tempfile.gettempdir()), args.min_free_gb)
    if args.source == "mysql":
        if not args.mysql_specimens:
            parser.error("--mysql-specimens is required for mysql")
        candidates = from_mysql(
            args.mysql_specimens,
            max_per_file=args.max_per_file,
            max_context=args.max_context,
            max_total=args.max_total,
            candidate_offset=args.candidate_offset,
        )
        with MariaDBServer(args.basedir, workdir=args.workdir) as server:
            report = _write_corpus(
                candidates,
                server,
                args.dest,
                max_rows=args.max_rows,
                timeout=args.timeout,
                max_total=args.max_total,
            )
    else:
        test_dir = Path(args.test_dir or Path(args.basedir) / "mariadb-test")
        tests = args.tests if args.tests is not None else _default_tests(test_dir)
        if not tests:
            parser.error("No existing MariaDB tests were selected")
        source_files = []

        def native_candidates():
            for name in tests:
                _free_space(Path(args.workdir or tempfile.gettempdir()), args.min_free_gb)
                _free_space(Path("/tmp"), args.min_free_gb)
                path = _test_path(test_dir, name)
                if not path.is_file():
                    source_files.append({"name": name, "status": "missing"})
                    yield None, {"origin": "mariadb", "file": name, "reason": "test_missing"}
                    continue
                try:
                    statements = run_native_test(test_dir, name, args.mtr_timeout)
                    source_files.append(
                        {"name": name, "status": "collected", "statements": len(statements)}
                    )
                    print(f"{name}: collected {len(statements)} SQL statements", flush=True)
                    yield from from_native(
                        statements,
                        name,
                        max_per_file=args.max_per_file,
                        max_context=args.max_context,
                    )
                except Exception as error:
                    source_files.append(
                        {"name": name, "status": "failed", "error": str(error)[:400]}
                    )
                    yield None, {
                        "origin": "mariadb",
                        "file": name,
                        "reason": f"mtr_failed: {str(error)[:400]}",
                    }

        with MariaDBServer(args.basedir, workdir=args.workdir) as server:
            report = _write_corpus(
                native_candidates(),
                server,
                args.dest,
                max_rows=args.max_rows,
                timeout=args.timeout,
                max_total=args.max_total,
            )
        report["source_files"] = source_files
        if any(item["status"] != "collected" for item in source_files):
            report["status"] = "partial"
        Path(str(args.dest) + ".report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(json.dumps(report["summary"], ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
