import argparse
from collections import Counter, defaultdict
from functools import lru_cache
from functools import wraps
import hashlib
from itertools import zip_longest
import json
import logging
import os
from pathlib import Path
import random
import select
import signal
import shutil
import subprocess
import sys
import tempfile
import time

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .runtime import DEFAULT_ROOT, load_duckdb, static_extensions
from .sqllogic import Unsupported, events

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
SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "mysql", "sys", "performance_schema"}
VOLATILE = {
    "RAND",
    "RANDOM",
    "UUID",
    "UUIDV4",
    "UUIDV7",
    "GEN_RANDOM_UUID",
    "NOW",
    "CURRENT_TIMESTAMP",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "LOCALTIME",
    "LOCALTIMESTAMP",
    "TODAY",
    "GET_CURRENT_TIMESTAMP",
    "TRANSACTION_TIMESTAMP",
    "NEXTVAL",
    "CURRVAL",
    "SETSEED",
    "GETVARIABLE",
    "CURRENT_SETTING",
    "CURRENT_QUERY",
    "CURRENT_DATABASE",
    "CURRENT_SCHEMA",
    "TXID_CURRENT",
    "VERSION",
    "ERROR",
    "SLEEP",
    "BENCHMARK",
    "LAST_INSERT_ID",
    "FOUND_ROWS",
    "ROW_COUNT",
    "CONNECTION_ID",
}
EXTERNAL = {
    "QUERY",
    "QUERY_TABLE",
    "READ_BLOB",
    "READ_TEXT",
    "GLOB",
    "SQLITE_SCAN",
    "POSTGRES_SCAN",
    "MYSQL_SCAN",
    "HTTP_GET",
    "WRITE_LOG",
    "CHECKPOINT",
    "FORCE_CHECKPOINT",
}
HARNESS_PRAGMAS = {"ENABLE_VERIFICATION", "DISABLE_VERIFICATION"}


def bounded_sql(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if signal.getitimer(signal.ITIMER_REAL)[0]:
            return function(*args, **kwargs)

        def expired(signum, frame):
            raise Unsupported("sqlglot_processing_timeout:2s")

        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, 2)
        try:
            return function(*args, **kwargs)
        except RecursionError as error:
            raise Unsupported("sqlglot_recursion_limit") from error
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    return wrapped


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


@lru_cache(maxsize=4096)
@bounded_sql
def parse_sql(sql, dialect="duckdb"):
    if not isinstance(sql, str):
        raise Unsupported("SQL_must_be_text")
    if len(sql.encode("utf-8")) > 1024**2:
        raise Unsupported("SQL_exceeds_1_MiB")
    trees = sqlglot.parse(sql, read=dialect)
    if len(trees) != 1 or trees[0] is None or trees[0].find(exp.Command):
        raise Unsupported("unsupported_or_multiple_SQL_statements")
    for table in trees[0].find_all(exp.Table):
        if isinstance(table.this, exp.Identifier):
            start = table.this.meta.get("start")
            if start is not None and sql[start : start + 1] == "'":
                table.this.meta["implicit_file_scan"] = True
    return trees[0]


def function_name(node):
    return node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name().upper()


def check_tree(tree, query=False):
    if query and not isinstance(tree, (exp.Query, exp.Pivot)):
        raise Unsupported("not_a_read_query")
    for node in tree.walk():
        if isinstance(node, (exp.Into, exp.Parameter, exp.SessionParameter, exp.Placeholder)):
            raise Unsupported("parameters_or_stateful_SQL")
        if isinstance(node, exp.Table):
            if node.catalog or node.db and node.db.lower() != "main":
                raise Unsupported("cross_schema_reference")
            if node.name.lower().startswith(("duckdb_", "sqlite_", "pg_")):
                raise Unsupported("catalog_dependent_relation")
            if isinstance(node.this, exp.Literal) or node.this.meta.get("implicit_file_scan"):
                raise Unsupported("implicit_file_scan")
        if isinstance(node, exp.Func):
            name = function_name(node)
            if (
                name in VOLATILE
                or name in EXTERNAL
                or name.startswith(("READ_", "SCAN_", "DUCKDB_", "PRAGMA_", "PG_"))
            ):
                raise Unsupported("stateful_or_external_function:" + name)
        if isinstance(
            node, (exp.TableSample, exp.CurrentDate, exp.CurrentTime, exp.CurrentTimestamp)
        ):
            raise Unsupported("volatile_query")
        if node.args.get("locks"):
            raise Unsupported("locking_read")
    for node in tree.find_all(exp.Select, exp.Union, exp.Intersect, exp.Except):
        if (node.args.get("limit") or node.args.get("offset")) and not node.args.get("order"):
            raise Unsupported("unordered_limit_or_offset")
    if query:
        if tree.find(exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop):
            raise Unsupported("write_inside_query")
        return
    if isinstance(tree, (exp.Create, exp.Drop)):
        if tree.args.get("kind") not in {"TABLE", "VIEW", "INDEX"}:
            raise Unsupported("unsupported_schema_object:" + str(tree.args.get("kind")))
    elif isinstance(tree, exp.Alter):
        if tree.args.get("kind") != "TABLE":
            raise Unsupported("unsupported_alter")
    elif not isinstance(
        tree,
        (
            exp.Insert,
            exp.Update,
            exp.Delete,
            exp.TruncateTable,
            exp.Analyze,
            exp.Transaction,
            exp.Commit,
            exp.Rollback,
        ),
    ):
        raise Unsupported("unsupported_setup:" + type(tree).__name__)


@lru_cache(maxsize=4096)
@bounded_sql
def suffix_sql(sql, suffix):
    tree = parse_sql(sql)
    scopes, cte_refs = list(traverse_scope(tree)), set()
    for scope in scopes:
        for table in scope.tables:
            source = scope.sources.get(table.alias_or_name)
            if source is not None and not isinstance(source, exp.Table):
                cte_refs.add(id(table))
    patches, renamed = {}, {}

    def patch(identifier):
        if not isinstance(identifier, exp.Identifier):
            raise Unsupported("unrepresented_identifier")
        start, end = identifier.meta.get("start"), identifier.meta.get("end")
        if start is None or end is None:
            raise Unsupported("missing_identifier_source_span")
        name = identifier.name + "_" + suffix
        patches[start, end + 1] = '"' + name.replace('"', '""') + '"'

    for table in tree.find_all(exp.Table):
        if id(table) not in cte_refs and isinstance(table.this, exp.Identifier):
            patch(table.this)
            renamed[id(table)] = table
    for node in tree.find_all(exp.Index):
        if node.this is not None:
            patch(node.this)
    for scope in scopes:
        for column in scope.columns + scope.stars:
            source = scope.sources.get(column.table)
            if isinstance(source, exp.Table) and not source.alias and id(source) in renamed:
                patch(column.args["table"])
    if isinstance(tree, (exp.Update, exp.Delete)):
        targets = {
            t.alias_or_name: t
            for t in tree.find_all(exp.Table)
            if t.find_ancestor(exp.Select) is None
        }
        for column in tree.find_all(exp.Column):
            target = targets.get(column.table)
            if column.find_ancestor(exp.Select) is None and target is not None and not target.alias:
                patch(column.args["table"])
    for (start, end), replacement in sorted(patches.items(), reverse=True):
        sql = sql[:start] + replacement + sql[end:]
    return sql


def specimen(context, query, name):
    return dict(zip(KEYS, (list(context), [query], query, [], 0, 0, [], name)))


def native_candidates(root, tests=None, max_per_file=30, max_context=120):
    root = Path(root).resolve()
    paths = sorted(root.rglob("*.test")) if not tests else [(root / t).resolve() for t in tests]
    random.Random(42).shuffle(paths)
    for path in paths:
        if not path.is_relative_to(root) or path.suffix != ".test":
            raise ValueError("test must be a .test path inside --test-dir")
        name = path.relative_to(root).as_posix()
        suffix = hashlib.sha256(("duckdb/" + name).encode()).hexdigest()[:12]
        origin = {"origin": "duckdb", "file": name, "source_sha256": digest(path)}
        context, original, seen, count, edits = [], [], set(), 0, []
        try:
            for record in events(path, supported_extensions=static_extensions()):
                sql = record.sql.strip()
                tree = parse_sql(sql)
                if (
                    isinstance(tree, exp.Pragma)
                    and isinstance(tree.this, exp.Column)
                    and tree.this.name.upper() in HARNESS_PRAGMAS
                ):
                    edits.append(
                        {
                            "line": record.line,
                            "action": "omit_runner_verification_pragma",
                            "sql": sql,
                        }
                    )
                    continue
                if record.kind == "statement" and record.header[1] == "error":
                    if not isinstance(tree, (exp.Query, exp.Pivot)):
                        raise Unsupported(f"expected_error_write_at:{record.line}")
                    check_tree(tree, query=True)
                    continue
                if isinstance(tree, (exp.Query, exp.Pivot)):
                    try:
                        check_tree(tree, query=True)
                    except Unsupported as error:
                        if str(error) == "unordered_limit_or_offset":
                            yield None, {**origin, "line": record.line, "reason": str(error)}, None
                            continue
                        raise
                    query = suffix_sql(sql, suffix)
                    key = (tuple(context), query)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield specimen(context, query, "duckdb_" + name), {
                        **origin,
                        "line": record.line,
                        "source_sql": sql,
                        "adaptations": list(edits),
                        "identifier_suffix": suffix,
                    }, {
                        "data_modify": list(original),
                        "data_retrieve_list": [sql],
                        "data_retrieve": sql,
                    }
                    count += 1
                    if count >= max_per_file:
                        break
                else:
                    check_tree(tree)
                    context.append(suffix_sql(sql, suffix))
                    original.append(sql)
                    if len(context) > max_context:
                        raise Unsupported("context_too_long")
        except (Unsupported, sqlglot.errors.SqlglotError, OSError, ValueError) as error:
            yield None, {**origin, "reason": str(error)[:800]}, None


PHYSICAL_PROPERTIES = {
    "EngineProperty",
    "CharacterSetProperty",
    "CollateProperty",
    "RowFormatProperty",
    "CommentProperty",
    "ChecksumProperty",
    "AutoIncrementProperty",
    "KeyBlockSizeProperty",
}
PHYSICAL_CONSTRAINTS = {
    "CharacterSetColumnConstraint",
    "CollateColumnConstraint",
    "CommentColumnConstraint",
    "IndexColumnConstraint",
}


@lru_cache(maxsize=4096)
@bounded_sql
def migrate_mysql(sql):
    tree = parse_sql(sql, "mysql").copy()
    edits = []
    if isinstance(tree, exp.Use) and tree.this.name.lower() == "test":
        return None, ["omit_USE_test"]
    if isinstance(tree, (exp.Describe, exp.Show)):
        return None, ["omit_mysql_metadata_read"]
    if isinstance(tree, exp.Analyze):
        if tree.args.get("options") or tree.args.get("partition") or tree.args.get("mode"):
            raise Unsupported("unsupported_mysql_ANALYZE_options")
        tree.set("kind", None)
        edits.append("mysql_ANALYZE_TABLE_to_ANALYZE")
    if isinstance(tree, exp.Set):
        for setting in tree.expressions:
            if setting.args.get("kind") in {"NAMES", "CHARACTER SET"}:
                continue
            left = setting.this.this if isinstance(setting.this, exp.EQ) else None
            if left is None or left.name.lower() not in {"optimizer_switch", "optimizer_trace"}:
                raise Unsupported("unsupported_mysql_session_setting")
            if setting.args.get("kind") in {"GLOBAL", "PERSIST", "PERSIST_ONLY"}:
                raise Unsupported("global_mysql_setting")
        return None, ["omit_mysql_connection_encoding_or_optimizer_setting"]
    for table in tree.find_all(exp.Table):
        if table.db.lower() == "test":
            table.set("db", None)
            edits.append("remove_test_schema_qualifier")
    for column in tree.find_all(exp.Column):
        if column.db.lower() == "test":
            column.set("db", None)
    for node in list(tree.walk()):
        name = type(node).__name__
        if name in PHYSICAL_PROPERTIES:
            node.pop()
            edits.append("omit_mysql_" + name)
        elif name in PHYSICAL_CONSTRAINTS:
            parent = node.parent
            (parent if isinstance(parent, exp.ColumnConstraint) else node).pop()
            edits.append("omit_mysql_" + name)
        elif isinstance(node, exp.Hint):
            node.pop()
            edits.append("omit_mysql_optimizer_hint")
        elif (
            isinstance(node, exp.DataType)
            and node.this
            in {
                exp.DataType.Type.TINYINT,
                exp.DataType.Type.SMALLINT,
                exp.DataType.Type.INT,
                exp.DataType.Type.BIGINT,
                exp.DataType.Type.UTINYINT,
                exp.DataType.Type.USMALLINT,
                exp.DataType.Type.UINT,
                exp.DataType.Type.UBIGINT,
                exp.DataType.Type.BLOB,
                exp.DataType.Type.BINARY,
                exp.DataType.Type.VARBINARY,
            }
            and node.expressions
            and node.find_ancestor(exp.ColumnDef) is not None
        ):
            node.set("expressions", [])
            edits.append("remove_mysql_integer_display_or_blob_width")
    check_tree(tree, query=isinstance(tree, exp.Query))
    try:
        translated = tree.sql(dialect="duckdb", unsupported_level=sqlglot.ErrorLevel.RAISE)
    except (KeyError, NotImplementedError) as error:
        raise Unsupported("mysql_generator_unsupported:" + str(error)) from error
    check_tree(parse_sql(translated), query=isinstance(tree, exp.Query))
    return translated, edits + ["sqlglot_mysql_to_duckdb"]


def migrate_mysql_setup(sql):
    tree = parse_sql(sql, "mysql")
    if isinstance(tree, exp.Drop) and tree.args.get("tables"):
        if not tree.args.get("exists") or tree.args.get("kind") not in {"TABLE", "VIEW"}:
            raise Unsupported("multi_drop_requires_IF_EXISTS")
        statements, changes = [], ["split_mysql_multi_object_drop"]
        for target in [tree.this] + tree.args["tables"]:
            part = tree.copy()
            part.set("this", target.copy())
            part.set("tables", None)
            translated, edits = migrate_mysql(part.sql(dialect="mysql"))
            statements.append(translated)
            changes.extend(edits)
        return statements, changes
    translated, changes = migrate_mysql(sql)
    return [translated] if translated else [], changes


def mysql_candidates(path, max_per_file=40, max_context=120):
    buckets, source_hash, counts = defaultdict(list), digest(path), Counter()
    with Path(path).open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            obj = json.loads(line)
            name = str(obj.get("file_name") or f"unknown_{index}")
            if len(buckets[name]) >= max_per_file:
                counts["per_file_candidate_cap"] += 1
                continue
            context = obj.get("data_modify") or []
            if len(context) > max_context:
                counts["context_too_long"] += 1
                continue
            suffix = hashlib.sha256(("mysql/" + name).encode()).hexdigest()[:12]
            rewritten, edits = [], []
            try:
                for sql in context:
                    translated, changes = migrate_mysql_setup(sql)
                    edits.extend(changes)
                    rewritten.extend(suffix_sql(s, suffix) for s in translated)
                    if len(rewritten) > max_context:
                        raise Unsupported("adapted_context_too_long")
            except (Unsupported, sqlglot.errors.SqlglotError, ValueError) as error:
                counts["context:" + str(error).split("\n")[0][:180]] += 1
                continue
            queries = obj.get("data_retrieve_list") or [obj.get("data_retrieve")]
            for query_index, sql in enumerate(queries):
                if len(buckets[name]) >= max_per_file:
                    break
                try:
                    translated, changes = migrate_mysql(sql)
                    if translated is None:
                        raise Unsupported("empty_query")
                    check_tree(parse_sql(translated), query=True)
                    query = suffix_sql(translated, suffix)
                except (Unsupported, sqlglot.errors.SqlglotError, ValueError) as error:
                    counts["query:" + str(error).split("\n")[0][:180]] += 1
                    continue
                buckets[name].append(
                    (
                        specimen(rewritten, query, "mysql_" + name),
                        {
                            "origin": "mysql",
                            "file": name,
                            "index": index,
                            "query_index": query_index,
                            "source_sha256": source_hash,
                            "source_sql": sql,
                            "adaptations": sorted(set(edits + changes)),
                            "identifier_suffix": suffix,
                        },
                        None,
                    )
                )
    yield None, {"origin": "mysql", "reason": "prefilter", "counts": dict(counts)}, None
    names = sorted(buckets)
    random.Random(42).shuffle(names)
    for rank in range(max_per_file):
        for name in names:
            if rank < len(buckets[name]):
                yield buckets[name][rank]


class ReplayWorker:
    def __init__(self, workdir=DEFAULT_ROOT / "work", timeout=8, max_rows=10000):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.timeout, self.max_rows = timeout, max_rows
        self.proc, self.tmp, self.log = None, None, None
        self.buffer = b""

    def _start(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay_", dir=self.workdir)
        self.log = (self.workdir / "worker.stderr.log").open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", __package__ + ".replay_worker", "--temp-dir", self.tmp.name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            bufsize=0,
        )
        self.buffer = b""

    def request(self, obj, original=None, chain=None):
        if self.proc is None:
            self._start()
        request = (
            json.dumps(
                {"specimen": obj, "original": original, "chain": chain, "max_rows": self.max_rows}
            ).encode()
            + b"\n"
        )
        try:
            view = memoryview(request)
            while view:
                size = os.write(self.proc.stdin.fileno(), view)
                view = view[size:]
            deadline = time.monotonic() + self.timeout
            while b"\n" not in self.buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError("replay_wall_timeout")
                part = os.read(self.proc.stdout.fileno(), 65536)
                if not part:
                    raise RuntimeError("replay_worker_exited:" + str(self.proc.poll()))
                self.buffer += part
            line, self.buffer = self.buffer.split(b"\n", 1)
            return json.loads(line)
        except (OSError, TimeoutError, RuntimeError, ValueError) as error:
            self.close()
            return {"status": "rejected", "reason": str(error)}

    def close(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None
        if self.log:
            self.log.close()
            self.log = None
        if self.tmp:
            self.tmp.cleanup()
            self.tmp = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def output_paths(dest):
    return [Path(dest), Path(str(dest) + ".provenance.jsonl"), Path(str(dest) + ".report.json")]


def ensure_new(dest):
    paths = output_paths(dest)
    if any(p.exists() or p.is_symlink() for p in paths):
        raise FileExistsError(f"output already exists: {dest}")
    paths[0].parent.mkdir(parents=True, exist_ok=True)
    return paths


def checkpoint(path, report):
    pending = Path(str(path) + ".pending")
    pending.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(pending, path)


def write_corpus(
    candidates,
    dest,
    worker,
    max_total=10000,
    max_per_file=20,
    source=None,
    exclude_corpora=(),
    resume=False,
):
    paths = output_paths(dest) if resume else ensure_new(dest)
    counts, by_file, reasons, seen = Counter(), Counter(), Counter(), set()
    previous_by_file = Counter()
    history, previous_seconds, previous_failures = [], 0, []
    if resume:
        previous = json.loads(paths[2].read_text())
        if (
            previous.get("status") != "interrupted"
            or previous.get("version") != load_duckdb().__version__
        ):
            raise ValueError("resume requires an interrupted corpus of the same DuckDB version")
        for obj, _ in read_aligned(dest):
            seen.add(json.dumps([obj["file_name"], obj["data_modify"], obj["data_retrieve"]]))
            by_file[obj["file_name"]] += 1
        if sum(by_file.values()) != previous.get("counts", {}).get("accepted", 0):
            raise ValueError("interrupted corpus count differs from its aligned records")
        history = list(previous.get("resume_history", []))
        snapshot = Path(str(dest) + f".resume_{len(history) + 1}.report.json")
        with snapshot.open("x", encoding="utf-8") as stream:
            json.dump(previous, stream, ensure_ascii=False, indent=2)
        history.append({"report": str(snapshot), "sha256": digest(snapshot)})
        previous_seconds = previous.get("seconds", 0)
        previous_failures = previous.get("failures", [])
        counts.update(previous.get("counts", {}))
        reasons.update(previous.get("rejection_reasons", {}))
    for path in exclude_corpora:
        previous_report = json.loads(Path(str(path) + ".report.json").read_text())
        if previous_report.get("status") != "complete":
            raise ValueError("exclusion corpus must be complete")
        if previous_report.get("version") != load_duckdb().__version__:
            raise ValueError("exclusion corpus uses a different DuckDB version")
        for obj, _ in read_aligned(path):
            key = json.dumps([obj["file_name"], obj["data_modify"], obj["data_retrieve"]])
            if key not in seen:
                seen.add(key)
                previous_by_file[obj["file_name"]] += 1
    started = time.monotonic()
    report = {
        "status": "running",
        "version": load_duckdb().__version__,
        "sqlglot_version": sqlglot.__version__,
        "destination": str(dest),
        "source": source,
        "static_extensions": sorted(static_extensions()),
        "excluded_corpora": list(map(str, exclude_corpora)),
        "collection_mode": "supported_prefix_independently_replayed_not_official_suite",
        "limits": {
            "max_total": max_total,
            "max_per_file": max_per_file,
            "timeout_per_candidate": worker.timeout,
            "max_rows": worker.max_rows,
            "sqlglot_timeout_seconds": 2,
            "max_SQL_bytes": 1024**2,
        },
        "validation": "fresh_database_two_bag_reads_and_native_original_parity",
        "resume_history": history,
        "counting": "cumulative_attempts_including_retries" if history else "single_batch",
        "failures": previous_failures,
    }

    def save(status):
        report.update(
            status=status,
            counts=dict(counts),
            accepted_by_file=dict(by_file),
            rejection_reasons=dict(reasons),
            seconds=round(previous_seconds + time.monotonic() - started, 2),
        )
        checkpoint(paths[2], report)

    save("running")
    try:
        mode = "a" if resume else "x"
        with paths[0].open(mode, encoding="utf-8") as out, paths[1].open(
            mode, encoding="utf-8"
        ) as meta:
            for obj, origin, original in candidates:
                if obj is None:
                    counts["filtered_events"] += 1
                    reasons[origin["reason"]] += 1
                    if "counts" in origin:
                        report["prefilter"] = origin["counts"]
                    if len(report["failures"]) < 300:
                        report["failures"].append(origin)
                    continue
                if by_file[obj["file_name"]] + previous_by_file[obj["file_name"]] >= max_per_file:
                    counts["per_file_cap_unattempted"] += 1
                    continue
                key = json.dumps([obj["file_name"], obj["data_modify"], obj["data_retrieve"]])
                if key in seen:
                    counts["duplicates"] += 1
                    continue
                seen.add(key)
                counts["attempted"] += 1
                result = worker.request(obj, original)
                if result["status"] != "ok":
                    counts["rejected"] += 1
                    reason = result.get("reason", "unknown")
                    reasons[reason.split("\n")[0][:200]] += 1
                    if len(report["failures"]) < 300:
                        report["failures"].append({**origin, **result})
                else:
                    origin["validation"] = result
                    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    meta.write(json.dumps(origin, ensure_ascii=False) + "\n")
                    by_file[obj["file_name"]] += 1
                    counts["accepted"] += 1
                    out.flush()
                    meta.flush()
                if counts["attempted"] % 100 == 0:
                    save("running")
                    print(json.dumps(counts), flush=True)
                if counts["accepted"] >= max_total:
                    report["stopped_at_total_cap"] = True
                    break
        save("complete")
    except BaseException:
        save("interrupted")
        raise
    return report


def read_aligned(path):
    with Path(path).open(encoding="utf-8") as data, Path(str(path) + ".provenance.jsonl").open(
        encoding="utf-8"
    ) as meta:
        for index, (line, origin) in enumerate(zip_longest(data, meta), 1):
            if line is None or origin is None:
                raise ValueError(f"provenance length mismatch: {path}:{index}")
            obj, info = json.loads(line), json.loads(origin)
            if tuple(obj) != KEYS or obj["data_retrieve_list"] != [obj["data_retrieve"]]:
                raise ValueError(f"invalid specimen format: {path}:{index}")
            if info.get("validation", {}).get("status") != "ok":
                raise ValueError(f"unverified specimen: {path}:{index}")
            yield obj, info


def merge(inputs, dest):
    paths = ensure_new(dest)
    reports = [json.loads(Path(str(p) + ".report.json").read_text()) for p in inputs]
    if any(r.get("status") != "complete" for r in reports):
        raise ValueError("cannot merge incomplete input")
    if len({r["version"] for r in reports}) != 1:
        raise ValueError("cannot merge different DuckDB runtime versions")
    for path in inputs:
        for _ in read_aligned(path):
            pass
    seen, counts = set(), Counter()
    with paths[0].open("x", encoding="utf-8") as out, paths[1].open("x", encoding="utf-8") as meta:
        for path in inputs:
            for obj, origin in read_aligned(path):
                key = json.dumps([obj["file_name"], obj["data_modify"], obj["data_retrieve"]])
                if key in seen:
                    counts["duplicates"] += 1
                    continue
                seen.add(key)
                out.write(json.dumps(obj, ensure_ascii=False) + "\n")
                meta.write(json.dumps(origin, ensure_ascii=False) + "\n")
                counts[origin["origin"]] += 1
    report = {
        "status": "complete",
        "version": reports[0]["version"],
        "counts": dict(counts),
        "inputs": list(map(str, inputs)),
        "input_sha256": {str(p): digest(p) for p in inputs},
        "specimens": len(seen),
    }
    checkpoint(paths[2], report)
    return report


def audit(path, worker, chains=5, chain_length=20, seed=42):
    groups = defaultdict(list)
    for obj, _ in read_aligned(path):
        groups[obj["file_name"]].append(obj)
    if len(groups) < chain_length:
        raise ValueError("not enough distinct source files for chain length")
    rng, results = random.Random(seed), []
    for index in range(chains):
        chosen = [rng.choice(groups[name]) for name in rng.sample(sorted(groups), chain_length)]
        result = worker.request(None, chain=chosen)
        results.append({"chain": index, "files": [s["file_name"] for s in chosen], **result})
    return {
        "status": "ok" if all(r["status"] == "ok" for r in results) else "failed",
        "version": load_duckdb().__version__,
        "path": str(path),
        "sha256": digest(path),
        "seed": seed,
        "chains": chains,
        "chain_length": chain_length,
        "results": results,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a DuckDB corpus from native tests or MySQL samples."
    )
    parser.add_argument("source", choices=["native", "mysql", "merge", "audit"])
    parser.add_argument("--test-dir", default=str(DEFAULT_ROOT / "source/duckdb-2.0.0/test/sql"))
    parser.add_argument("--tests", nargs="+", help="relative .test paths under --test-dir")
    parser.add_argument("--workdir", default=str(DEFAULT_ROOT / "work"))
    parser.add_argument("--mysql-specimens", default="corpora/mysql.jsonl")
    parser.add_argument("--inputs", nargs="+")
    parser.add_argument(
        "--exclude-corpus",
        action="append",
        default=[],
        help="completed corpus to omit when collecting an incremental batch",
    )
    parser.add_argument(
        "--resume", action="store_true", help="resume an interrupted aligned destination"
    )
    parser.add_argument("--path")
    parser.add_argument("--dest", required=True)
    parser.add_argument("--max-total", type=int, default=10000)
    parser.add_argument("--max-per-file", type=int, default=20)
    parser.add_argument("--candidates-per-file", type=int, default=40)
    parser.add_argument("--max-context", type=int, default=120)
    parser.add_argument("--timeout", type=float, default=8)
    parser.add_argument("--max-rows", type=int, default=10000)
    parser.add_argument("--chains", type=int, default=5)
    parser.add_argument("--chain-length", type=int, default=20)
    args = parser.parse_args(argv)
    if any(
        getattr(args, key) <= 0
        for key in (
            "max_total",
            "max_per_file",
            "candidates_per_file",
            "max_context",
            "timeout",
            "max_rows",
            "chains",
            "chain_length",
        )
    ):
        parser.error("limits must be positive")
    logging.getLogger("sqlglot").setLevel(logging.ERROR)
    if args.source == "merge":
        if not args.inputs:
            parser.error("--inputs required")
        print(json.dumps(merge(args.inputs, args.dest)))
        return
    Path(args.workdir).mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.workdir).free < 1024**3:
        parser.error("less than 1 GiB free on work disk")
    with ReplayWorker(args.workdir, args.timeout, args.max_rows) as worker:
        if args.source == "audit":
            if not args.path:
                parser.error("--path required")
            if Path(args.dest).exists():
                raise FileExistsError(args.dest)
            report = audit(args.path, worker, args.chains, args.chain_length)
            checkpoint(Path(args.dest), report)
            print(report["status"])
            if report["status"] != "ok":
                raise SystemExit(1)
            return
        if args.source == "native":
            source_release = Path(args.test_dir).resolve().parent.parent.name
            if (
                source_release.startswith("duckdb-")
                and source_release[7:] != load_duckdb().__version__
            ):
                raise ValueError("test source release differs from DuckDB runtime version")
            candidates = native_candidates(
                args.test_dir, args.tests, args.candidates_per_file, args.max_context
            )
            source = {
                "origin": "duckdb",
                "test_dir": str(args.test_dir),
                "test_files": len(list(Path(args.test_dir).rglob("*.test"))),
                "tests": args.tests,
                "candidates_per_file": args.candidates_per_file,
            }
        else:
            candidates = mysql_candidates(
                args.mysql_specimens, args.candidates_per_file, args.max_context
            )
            source = {
                "origin": "mysql",
                "path": str(args.mysql_specimens),
                "sha256": digest(args.mysql_specimens),
                "candidates_per_file": args.candidates_per_file,
            }
        report = write_corpus(
            candidates,
            args.dest,
            worker,
            args.max_total,
            args.max_per_file,
            source,
            args.exclude_corpus,
            args.resume,
        )
        print(json.dumps(report["counts"]))


if __name__ == "__main__":
    main()
