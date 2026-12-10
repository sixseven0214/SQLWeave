import argparse
from collections import Counter, defaultdict
import hashlib
from functools import lru_cache
import json
import os
from pathlib import Path
import random
import re
import shutil
import time

import pymysql
import sqlglot
from sqlglot import exp
import sqlparse

from .tidb_connection import DEFAULT_ROOT, TiDBServer

KEYS = (
    "data_modify",
    "data_retrieve_list",
    "data_retrieve",
    "retrieve_result",
    "result_columns",
    "result_lines",
    "result_types",
    "file_name",
)
UNSAFE = re.compile(
    r"(?is)\b(?:GLOBAL|PERSIST|OUTFILE|DUMPFILE|LOAD_FILE|LOAD\s+DATA|"
    r"CREATE\s+(?:USER|DATABASE|SCHEMA)|DROP\s+(?:USER|DATABASE|SCHEMA)|"
    r"ALTER\s+(?:USER|DATABASE|SCHEMA)|GRANT|REVOKE|SHUTDOWN|KILL|"
    r"INSTALL|BACKUP|RESTORE|IMPORT|EXPORT|FLASHBACK|ADMIN|"
    r"PREPARE|EXECUTE|DEALLOCATE|USE)\b"
)
VOLATILE = re.compile(
    r"(?i)\b(?:RAND|RANDOM_BYTES|UUID|UUID_SHORT|NOW|SYSDATE|"
    r"CURRENT_TIMESTAMP|CURRENT_TIME|CURRENT_DATE|CURDATE|CURTIME|"
    r"UTC_TIMESTAMP|SLEEP|BENCHMARK|CONNECTION_ID|LAST_INSERT_ID|"
    r"FOUND_ROWS|ROW_COUNT|NEXTVAL|SETVAL|GET_LOCK|RELEASE_LOCK|"
    r"TIDB_CURRENT_TSO|TIDB_LAST_TXN_INFO|TIDB_BOUNDED_STALENESS)\b"
)
LIMITS = re.compile(
    r"(?i)\b(?:MAX_EXECUTION_TIME|MAX_STATEMENT_TIME|MAX_JOIN_SIZE|"
    r"SQL_BIG_SELECTS|SQL_SELECT_LIMIT|SQL_SAFE_UPDATES|TIDB_SNAPSHOT|"
    r"TIDB_READ_STALENESS|TRANSACTION_READ_ONLY|NO_BACKSLASH_ESCAPES)\b"
)
SYSTEM = {"mysql", "sys", "information_schema", "performance_schema", "metrics_schema"}


def tree_for(sql):
    trees = sqlglot.parse(sql, read="mysql")
    if len(trees) != 1 or trees[0] is None or isinstance(trees[0], exp.Command):
        raise ValueError("unsupported_or_multiple_statements")
    return trees[0]


@lru_cache(maxsize=4096)
def safe_sql(sql, query=False):
    if not isinstance(sql, str) or UNSAFE.search(sql) or VOLATILE.search(sql) or LIMITS.search(sql):
        return False
    if "@" in sql or "/*!" in sql or re.search(r"(?i)\bSET_VAR\s*\(", sql):
        return False
    try:
        tree = tree_for(sql)
    except (sqlglot.errors.SqlglotError, ValueError):
        return not query and ddl_target(sql) is not None
    if any(t.db and t.db.lower() != "test" for t in tree.find_all(exp.Table)):
        return False
    if any(t.name.lower() in SYSTEM for t in tree.find_all(exp.Table)):
        return False
    if query:
        if not isinstance(tree, exp.Query):
            return False
        if any(
            isinstance(n, (exp.Into, exp.PropertyEQ)) or n.args.get("locks") for n in tree.walk()
        ):
            return False
        if tree.find(exp.Limit, exp.Offset, exp.Window):
            return False
        return True
    return bool(
        re.match(
            r"(?is)^\s*(?:CREATE\s+(?:TEMPORARY\s+)?(?:TABLE|VIEW)|"
            r"DROP\s+(?:TEMPORARY\s+)?(?:TABLE|VIEW)|ALTER\s+TABLE|"
            r"INSERT|REPLACE|UPDATE|DELETE|TRUNCATE|SET\s|"
            r"CREATE\s+(?:UNIQUE\s+)?INDEX|DROP\s+INDEX|"
            r"ANALYZE\s+TABLE|BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK|"
            r"SAVEPOINT|RELEASE\s+SAVEPOINT)\b",
            sql,
        )
    )


def ddl_target(sql):
    if re.search(r"(?i)\b(?:REFERENCES|LIKE|SELECT|AS)\b", sql):
        return None
    return re.match(
        r"(?is)^\s*CREATE\s+(?:TEMPORARY\s+)?TABLE\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?(`[^`]+`|[a-z_][\w$]*)\s*(?=\()",
        sql,
    )


def suffix_sql(sql, suffix):
    from src.Transformer import _format_mysql_table_suffix

    try:
        result = _format_mysql_table_suffix(sql, suffix)
    except Exception:
        match = ddl_target(sql)
        if match is None:
            raise
        name = match[1].strip("`") + "_" + suffix
        if len(name) > 64:
            raise ValueError("identifier too long")
        return sql[: match.start(1)] + "`" + name + "`" + sql[match.end(1) :]
    tree = tree_for(result)
    for table in tree.find_all(exp.Table):
        if table.db.lower() == "test":
            table.set("db", None)
    for column in tree.find_all(exp.Column):
        if column.db.lower() == "test":
            column.set("db", None)
    return tree.sql(dialect="mysql")


def specimen(context, query, name):
    return dict(zip(KEYS, (list(context), [query], query, [], 0, 0, [], name)))


def mysql_candidates(path, max_per_file, max_context, max_total):
    buckets, skips = defaultdict(list), Counter()
    with Path(path).open() as stream:
        for index, line in enumerate(stream):
            obj = json.loads(line)
            name = str(obj.get("file_name") or f"unknown_{index}")
            if len(buckets[name]) >= max_per_file:
                skips["per_file_cap"] += 1
                continue
            context = obj.get("data_modify") or []
            if len(context) > max_context or any(not safe_sql(s) for s in context):
                skips["context_filtered"] += 1
                continue
            queries = obj.get("data_retrieve_list") or [obj.get("data_retrieve")]
            query = next((q for q in queries if safe_sql(q, query=True)), None)
            if query is None:
                skips["query_filtered"] += 1
                continue
            try:
                suffix = hashlib.sha256(("mysql/" + name).encode()).hexdigest()[:10]
                rewritten = [suffix_sql(s, suffix) for s in context]
                query = suffix_sql(query, suffix)
            except Exception:
                skips["rename_failed"] += 1
                continue
            buckets[name].append(
                (
                    specimen(rewritten, query, "mysql_" + name),
                    {"origin": "mysql", "file": name, "index": index},
                )
            )
    yield None, {"origin": "mysql", "reason": "prefilter", "counts": dict(skips)}
    names = sorted(buckets)
    random.Random(42).shuffle(names)
    count = 0
    for rank in range(max_per_file):
        for name in names:
            if rank < len(buckets[name]):
                yield buckets[name][rank]
                count += 1
                if count >= max_total:
                    return


class NativeUnsupported(ValueError):
    pass


def split_complete(text):
    start = i = 0
    quote = None
    comment = None
    statements = []
    while i < len(text):
        ch = text[i]
        following = text[i : i + 2]
        if comment == "line":
            if ch == "\n":
                comment = None
        elif comment == "block":
            if following == "*/":
                comment = None
                i += 1
        elif quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 1
                else:
                    quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "#" or (following == "--" and (i + 2 == len(text) or text[i + 2].isspace())):
            comment = "line"
        elif following == "/*":
            comment = "block"
            i += 1
        elif ch == ";":
            statements.append(text[start : i + 1])
            start = i + 1
        i += 1
    return statements, text[start:]


def native_events(path):
    buffer, expected = "", False
    harmless = {
        "sorted_result",
        "enable_query_log",
        "disable_query_log",
        "enable_result_log",
        "disable_result_log",
        "enable_warnings",
        "disable_warnings",
    }
    for lineno, line in enumerate(Path(path).read_text().splitlines(True), 1):
        stripped = line.strip()
        if not buffer.strip() and (not stripped or stripped.startswith("#")):
            continue
        if not buffer.strip() and stripped.startswith("--"):
            command = stripped[2:].strip().split(None, 1)[0] if stripped[2:].strip() else ""
            if command == "error":
                expected = True
            elif command not in harmless and not stripped.startswith("-- "):
                raise NativeUnsupported(f"unsupported directive at {lineno}: {stripped}")
            continue
        buffer += line
        if len(buffer) > 1024 * 1024:
            raise NativeUnsupported("SQL buffer exceeds 1 MiB")
        parts, buffer = split_complete(buffer)
        for part in parts:
            sql = part.strip()
            sql = re.sub(r"(?m)^\s*(?:#|-- ).*(?:\n|$)", "", sql).strip()
            if sql:
                yield lineno, sql, expected
                expected = False
    if sqlparse.format(buffer, strip_comments=True).strip():
        raise NativeUnsupported("unterminated SQL at EOF")
    if expected:
        raise NativeUnsupported("dangling expected-error directive")


def native_candidates(root, tests, max_per_file, max_context):
    root = Path(root)
    paths = sorted(root.rglob("*.test")) if not tests else [root / (t + ".test") for t in tests]
    for path in paths:
        name = path.relative_to(root).with_suffix("").as_posix()
        suffix = hashlib.sha256(("tidb/" + name).encode()).hexdigest()[:10]
        context, seen, accepted = [], set(), 0
        try:
            for index, sql, expected in native_events(path):
                if expected:
                    if safe_sql(sql, query=True):
                        continue
                    raise NativeUnsupported(f"expected-error write at {index}")
                if re.fullmatch(r"(?is)USE\s+`?test`?\s*;", sql):
                    continue
                if safe_sql(sql, query=True):
                    query = suffix_sql(sql, suffix)
                    key = (tuple(context), query)
                    if key not in seen:
                        seen.add(key)
                        yield specimen(context, query, "tidb_" + name), {
                            "origin": "tidb",
                            "file": name,
                            "line": index,
                            "source_sql": sql,
                            "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        }
                        accepted += 1
                        if accepted >= max_per_file:
                            break
                elif re.match(r"(?is)^(SELECT|WITH|EXPLAIN|DESC|DESCRIBE|SHOW)\b", sql):
                    if (
                        re.match(r"(?is)^WITH\b", sql)
                        or "@" in sql
                        or VOLATILE.search(sql)
                        or re.search(r"(?i)\b(?:INTO|ANALYZE)\b", sql)
                    ):
                        raise NativeUnsupported(f"stateful read at {index}")
                elif safe_sql(sql):
                    context.append(suffix_sql(sql, suffix))
                else:
                    raise NativeUnsupported(f"unsupported setup at {index}: {sql[:100]}")
                if len(context) > max_context:
                    raise NativeUnsupported("context_too_long")
        except Exception as error:
            yield None, {"origin": "tidb", "file": name, "reason": str(error)[:600]}


def execute(cursor, sql, max_rows):
    cursor.execute(sql)
    if cursor.description:
        for _ in range(max_rows + 1):
            if cursor.fetchone() is None:
                return
        raise ValueError(f"result exceeds {max_rows} rows")


def verify(server, obj, timeout=8, max_rows=10000):
    with server.connect(timeout) as admin, admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS test")
        cur.execute("CREATE DATABASE test")
    conn = server.connect(timeout, "test")
    try:
        cur = conn.cursor(pymysql.cursors.SSCursor)
        cur.execute(f"SET SESSION max_execution_time={timeout * 1000}")
        for index, sql in enumerate(obj["data_modify"]):
            try:
                execute(cur, sql, max_rows)
            except Exception as error:
                raise ValueError(f"setup[{index}]: {error}") from error
        execute(cur, obj["data_retrieve"], max_rows)
        if cur.description is None:
            raise ValueError("query returned no columns")
    finally:
        conn.close()


def write_corpus(candidates, server, dest, timeout, max_rows, max_total, verify_fn=None):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    paths = [dest, Path(str(dest) + ".provenance.jsonl"), Path(str(dest) + ".report.json")]
    if any(p.exists() for p in paths):
        raise FileExistsError(f"output already exists: {dest}")
    counts, by_file, failures = Counter(), Counter(), []
    started = time.time()
    report = {
        "status": "running",
        "version": server.version,
        "storage": "unistore",
        "collection_mode": "supported_prefix_replayed_not_full_official_suite",
        "sqlglot_version": sqlglot.__version__,
        "server_directory": str(server.root),
        "destination": str(dest),
    }

    def checkpoint(status):
        report.update(
            status=status,
            counts=dict(counts),
            accepted_by_file=dict(by_file),
            failures=failures,
            seconds=round(time.time() - started, 2),
        )
        pending = Path(str(paths[2]) + ".pending")
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        os.replace(pending, paths[2])

    checkpoint("running")
    try:
        with dest.open("x") as out, paths[1].open("x") as meta:
            for obj, origin in candidates:
                if obj is None:
                    counts["filtered"] += 1
                    if len(failures) < 300:
                        failures.append(origin)
                    continue
                try:
                    (verify_fn or verify)(server, obj, timeout, max_rows)
                except Exception as error:
                    if server.proc.poll() is not None or isinstance(
                        error, pymysql.err.InterfaceError
                    ):
                        raise RuntimeError(f"TiDB session/server failed: {error}") from error
                    counts["rejected"] += 1
                    if len(failures) < 300:
                        failures.append({**origin, "reason": str(error)[:600]})
                else:
                    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    meta.write(json.dumps(origin, ensure_ascii=False) + "\n")
                    counts["accepted"] += 1
                    by_file[origin["file"]] += 1
                    out.flush()
                    meta.flush()
                if (counts["accepted"] + counts["rejected"]) % 20 == 0:
                    checkpoint("running")
                    print(dict(counts), flush=True)
                if counts["accepted"] >= max_total:
                    break
        checkpoint("complete")
    except BaseException:
        checkpoint("interrupted")
        raise
    return report


def merge(inputs, dest):
    dest = Path(dest)
    if dest.exists() or Path(str(dest) + ".provenance.jsonl").exists():
        raise FileExistsError(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    reports = [json.loads(Path(str(p) + ".report.json").read_text()) for p in inputs]
    if any(r["status"] != "complete" for r in reports):
        raise ValueError("cannot merge an incomplete corpus")
    seen, counts = set(), Counter()
    with dest.open("x") as out, Path(str(dest) + ".provenance.jsonl").open("x") as meta:
        for path in map(Path, inputs):
            report = json.loads(Path(str(path) + ".report.json").read_text())
            if report["status"] != "complete":
                raise ValueError(f"incomplete input: {path}")
            with path.open() as source, Path(str(path) + ".provenance.jsonl").open() as origins:
                for line in source:
                    origin_line = origins.readline()
                    origin = json.loads(origin_line)
                    obj = json.loads(line)
                    key = json.dumps(
                        [obj["file_name"], obj["data_modify"], obj["data_retrieve"]], sort_keys=True
                    )
                    if key not in seen:
                        seen.add(key)
                        out.write(line)
                        meta.write(origin_line)
                        counts[origin["origin"]] += 1
                if origins.readline():
                    raise ValueError(f"extra provenance: {path}")
    Path(str(dest) + ".report.json").write_text(
        json.dumps(
            {
                "status": "complete",
                "counts": dict(counts),
                "inputs": list(map(str, inputs)),
                "versions": [r["version"] for r in reports],
            },
            indent=2,
        )
    )
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a TiDB corpus from native tests or MySQL samples."
    )
    parser.add_argument("source", choices=["native", "mysql", "merge"])
    parser.add_argument("--binary", help="TiDB server executable; defaults to TIDB_BINARY or PATH")
    parser.add_argument(
        "--workdir", default=os.environ.get("TIDB_WORKDIR", str(DEFAULT_ROOT / "work"))
    )
    parser.add_argument(
        "--test-dir", default=str(DEFAULT_ROOT / "source/tidb-8.5.8/tests/integrationtest/t")
    )
    parser.add_argument("--tests", nargs="+")
    parser.add_argument("--mysql-specimens")
    parser.add_argument("--inputs", nargs="+")
    parser.add_argument("--dest", required=True)
    parser.add_argument("--max-per-file", type=int, default=20)
    parser.add_argument("--max-context", type=int, default=120)
    parser.add_argument("--max-total", type=int, default=3000)
    parser.add_argument("--timeout", type=int, default=8)
    parser.add_argument("--max-rows", type=int, default=10000)
    args = parser.parse_args(argv)
    if any(
        n <= 0
        for n in (args.max_per_file, args.max_context, args.max_total, args.timeout, args.max_rows)
    ):
        parser.error("limits must be positive")
    if args.source == "merge":
        if not args.inputs:
            parser.error("--inputs required")
        print(merge(args.inputs, args.dest))
        return
    Path(args.workdir).mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.workdir).free < 10 * 1024**3:
        parser.error("less than 10 GiB free on work disk")
    if args.source == "mysql":
        if not args.mysql_specimens:
            parser.error("--mysql-specimens required")
        candidates = mysql_candidates(
            args.mysql_specimens, args.max_per_file, args.max_context, args.max_total
        )
    else:
        candidates = native_candidates(
            args.test_dir, args.tests, args.max_per_file, args.max_context
        )
    with TiDBServer(args.binary, args.workdir) as server:
        report = write_corpus(
            candidates, server, args.dest, args.timeout, args.max_rows, args.max_total
        )
    print(json.dumps(report["counts"]), flush=True)


if __name__ == "__main__":
    main()
