from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import time

from src.extractor.specimen import Specimen
from src.Transformer import add_outer_aliases_only, format_table_suffix, SQLParseSkip
from src.extractor.sqlite_selection import choose, choose_budget, features
import sqlglot
from sqlglot import exp


@dataclass
class Options:
    timeout: float = 2.0
    max_rows: int = 10000
    max_samples: int = 0
    max_queries: int = 64
    max_bytes: int = 2 * 1024 * 1024


HEADER = re.compile(r"=== SQL EXECUTED(?:\s*\((.*?)\))?\s*===")
RESET = re.compile(r"=== RESET_DB ===")
FILE_OP = re.compile(r"=== (forcedelete|delete_file|copy_file|forcecopy)\s+(.*?)\s*===")
END = re.compile(r"^\s*={10,}\s*$")


def trace_events(path, stats):
    block = None
    connection = None
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            stats["lines"] += 1
            header = HEADER.search(line) if block is None else None
            if header:
                connection = header.group(1)
                block = []
            elif block is not None:
                if END.match(line):
                    sql = "".join(block).strip()
                    stats["trace_blocks"] += 1
                    if connection and not connection.startswith("db-"):
                        yield "barrier", connection
                    elif sql:
                        yield "sql", sql
                    block = None
                else:
                    block.append(line)
            elif RESET.search(line):
                yield "reset", ""
            else:
                match = FILE_OP.search(line)
                if match:
                    files = match.group(2).split()
                    if match.group(1) in {"forcedelete", "delete_file"} and "test.db" in files:
                        yield "reset", ""
                    else:
                        yield "barrier", match.group(0)
    if block is not None:
        stats["incomplete_blocks"] += 1


def split_sql(sql):
    start = 0
    for index, char in enumerate(sql):
        if char == ";" and sqlite3.complete_statement(sql[start : index + 1]):
            part = sql[start : index + 1].strip()
            if part:
                yield part
            start = index + 1
    tail = sql[start:].strip()
    if tail:
        yield tail


def sql_head(sql):
    return re.sub(r"\A(?:\s+|--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/)*", "", sql)


class Replay:
    def __init__(self, options, *, consumer_mode=False):
        self.options = options
        self.conn = sqlite3.connect(
            ":memory:", isolation_level="" if consumer_mode else None, cached_statements=0
        )
        if hasattr(self.conn, "enable_load_extension"):
            self.conn.enable_load_extension(False)
        self.conn.set_authorizer(self.authorize)
        self.writes = False
        self.blocked = False
        self.volatile = False

    def authorize(self, action, arg1, arg2, db, trigger):
        if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}:
            self.writes = True
        if action in {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH} or (
            action == sqlite3.SQLITE_FUNCTION
            and (arg2 or "").lower() in {"load_extension", "writefile", "readfile"}
        ):
            self.blocked = True
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() in {
            "writable_schema",
            "temp_store_directory",
            "data_store_directory",
        }:
            self.blocked = True
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in {
            "random",
            "randomblob",
            "changes",
            "total_changes",
            "last_insert_rowid",
            "current_date",
            "current_time",
            "current_timestamp",
        }:
            self.volatile = True
        return sqlite3.SQLITE_OK

    def execute(self, sql):
        self.writes = self.blocked = self.volatile = False
        if re.search(
            r"(?i)\b(date|time|datetime|julianday|unixepoch|strftime)\s*\([^)]*(?:'now'|localtime|utc)",
            sql,
        ) or re.search(r"(?i)\b(date|time|datetime|julianday|unixepoch)\s*\(\s*\)", sql):
            self.volatile = True
        deadline = time.monotonic() + self.options.timeout
        self.conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        cursor = self.conn.cursor()
        try:
            cursor.execute(sql)
            fingerprints = []
            if cursor.description:
                for index, row in enumerate(cursor):
                    if index >= self.options.max_rows:
                        raise RuntimeError("row_limit")
                    fingerprints.append(hashlib.sha256(repr(row).encode()).digest())
            return hashlib.sha256(b"".join(sorted(fingerprints))).hexdigest()
        finally:
            cursor.close()
            self.conn.set_progress_handler(None, 0)

    def close(self):
        self.conn.close()


def extract_events(events, *, suffix=None, options=None, stats=None, source_name=""):
    options = options or Options()
    stats = stats if stats is not None else Counter()
    samples = []
    sample_bytes = 0
    context = []
    pending = {}
    seen = set()
    tainted = False
    db = Replay(options)

    def rewrite(sql):
        if suffix is None:
            return sql
        head = sql_head(sql)
        if re.match(r"(?i)^CREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\b", head):
            identifier = r'(?:(?:"(?:[^"]|"")+"|`[^`]+`|\[[^]]+\]|[\w]+))'
            pattern = (
                r"(?is)^(CREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\s+"
                r"(?:IF\s+NOT\s+EXISTS\s+)?)(" + identifier + r")"
                r"(.*?\bON\s+)(" + identifier + r")(.*?\bBEGIN\s+)(.*)(\bEND\s*;?\s*)$"
            )
            match = re.match(pattern, head)
            if not match:
                raise ValueError("Unsupported trigger header")

            def trigger_name(name):
                if name[0] in '"`[':
                    closing = "]" if name[0] == "[" else name[0]
                    return name[:-1] + "_" + suffix + closing
                return name + "_" + suffix

            middle = match.group(5)
            when = re.search(r"(?is)\bWHEN\s+(.*?)\bBEGIN\s*$", middle)
            if when:
                condition = rewrite("SELECT 1 WHERE " + when.group(1))
                condition = condition.split(" WHERE ", 1)[1]
                middle = middle[: when.start()] + "WHEN " + condition + " BEGIN "
            body = "; ".join(rewrite(part).rstrip(";") for part in split_sql(match.group(6)))
            return (
                match.group(1)
                + trigger_name(match.group(2))
                + match.group(3)
                + trigger_name(match.group(4))
                + middle
                + body
                + "; END"
            )
        if re.match(r"(?i)^(PRAGMA|BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", head):
            return sql
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
        except sqlglot.errors.ParseError:
            return format_table_suffix(sql, suffix)
        if tree is None:
            return sql
        if isinstance(tree, (exp.Command, exp.Block)):
            return format_table_suffix(sql, suffix)
        aliases = {node.alias for node in tree.find_all(exp.Table) if node.alias}

        def renamed(identifier):
            if not isinstance(identifier, exp.Identifier):
                return identifier
            identifier = identifier.copy()
            identifier.set("this", identifier.name + "_" + suffix)
            return identifier

        for node in tree.walk():
            if isinstance(node, exp.Table):
                if node.name.lower() not in {
                    "sqlite_master",
                    "sqlite_schema",
                    "sqlite_temp_master",
                    "sqlite_temp_schema",
                }:
                    node.set("this", renamed(node.this))
            elif isinstance(node, exp.CTE):
                alias = node.args.get("alias")
                if alias:
                    alias.set("this", renamed(alias.this))
            elif isinstance(node, exp.Column):
                table = node.args.get("table")
                if table and table.name not in aliases and table.name.lower() not in {"old", "new"}:
                    node.set("table", renamed(table))
                if isinstance(node.parent, exp.In) and node.arg_key == "field":
                    node.set("this", renamed(node.this))
            elif isinstance(node, exp.Index):
                node.set("this", renamed(node.this))
        return tree.sql(dialect="sqlite")

    def trim_pending():
        if options.max_queries and len(pending) > options.max_queries * 2:
            selected = choose(list(pending), options.max_queries, features, lambda q: q)
            stats["query_candidates_pruned"] += len(pending) - len(selected)
            keep = set(selected)
            for query in list(pending):
                if query not in keep:
                    del pending[query]

    def sample_size(sample):
        return len((json.dumps(sample.to_json(), ensure_ascii=False) + "\n").encode("utf-8"))

    def retain_samples():
        return choose_budget(
            samples,
            options.max_bytes,
            options.max_samples,
            lambda s: frozenset().union(*(features(q) for q in s.data_retrieve_list)),
            lambda s: repr((s.data_modify, s.data_retrieve_list)),
            sample_size,
        )

    def flush():
        nonlocal sample_bytes
        if not pending:
            return
        verify = Replay(options, consumer_mode=True)
        try:
            if any(sql is None for sql in context):
                raise ValueError("unexportable context")
            for sql in context:
                verify.execute(sql)
            verify.conn.commit()
            specimen = Specimen(None)
            specimen.file_name = source_name
            specimen.set_data_modify(list(context))
            selected_queries = choose(list(pending), options.max_queries, features, lambda q: q)
            stats["query_candidates_pruned"] += len(pending) - len(selected_queries)
            for query in selected_queries:
                expected = pending[query]
                try:
                    query = add_outer_aliases_only(query, db_type="sqlite") or query
                    query = query.replace('"', "")
                    actual = verify.execute(query)
                    if actual != expected or verify.volatile or verify.writes:
                        stats["result_mismatch"] += 1
                        continue
                    key = hashlib.sha256(repr((context, query)).encode()).digest()
                    if key in seen:
                        stats["duplicates"] += 1
                        continue
                    seen.add(key)
                    specimen.add_data_retrieve(query)
                except (sqlite3.Error, RuntimeError, SQLParseSkip):
                    stats["verification_query_errors"] += 1
            if specimen.data_retrieve_list:
                samples.append(specimen)
                stats["verified_candidates"] += 1
                sample_bytes += sample_size(specimen)
                if (options.max_samples and len(samples) > options.max_samples * 2) or (
                    options.max_bytes and sample_bytes > options.max_bytes * 2
                ):
                    samples[:] = retain_samples()
                    sample_bytes = sum(sample_size(s) for s in samples)
        except (sqlite3.Error, RuntimeError, ValueError):
            stats["verification_context_errors"] += len(pending)
        finally:
            verify.close()
            pending.clear()

    try:
        for kind, payload in events:
            if kind == "reset":
                flush()
                db.close()
                db = Replay(options)
                context.clear()
                tainted = False
                stats["resets"] += 1
                continue
            if kind == "barrier":
                flush()
                tainted = True
                stats["unsupported_events"] += 1
                continue
            for sql in split_sql(payload):
                head = sql_head(sql)
                if not head:
                    continue
                query = bool(re.match(r"(?i)^(SELECT|WITH|VALUES)\b", head))
                if not query:
                    flush()
                if tainted:
                    stats["tainted_statements"] += 1
                    continue
                before = (db.conn.total_changes, db.conn.in_transaction)
                try:
                    result = db.execute(sql)
                    stats["executed"] += 1
                except (sqlite3.Error, RuntimeError) as exc:
                    stats["execution_errors"] += 1
                    stats["timeouts" if "interrupt" in str(exc) else "other_errors"] += 1
                    after = (db.conn.total_changes, db.conn.in_transaction)
                    if db.blocked or after != before or (db.writes and "interrupt" in str(exc)):
                        flush()
                        tainted = True
                        stats["tainted_segments"] += 1
                    continue
                if db.volatile:
                    stats["volatile_statements"] += 1
                    if not query or db.writes:
                        tainted = True
                    continue
                try:
                    exported = rewrite(sql)
                except Exception:
                    exported = None
                    stats["rewrite_errors"] += 1
                if query and not db.writes:
                    if exported:
                        pending[exported] = result
                        trim_pending()
                else:
                    flush()
                    dml = bool(re.match(r"(?i)^(INSERT|UPDATE|DELETE|REPLACE|WITH)\b", head))
                    if dml and not before[1] and not db.conn.in_transaction:
                        context.extend(["BEGIN", exported, "COMMIT"])
                    else:
                        context.append(exported)
        flush()
    finally:
        db.close()
    samples = retain_samples()
    stats["output_bytes"] = sum(sample_size(s) for s in samples)
    stats["samples"] = len(samples)
    stats["queries"] = sum(len(s.data_retrieve_list) for s in samples)
    stats["sample_candidates_pruned"] = stats["verified_candidates"] - len(samples)
    return samples


def extract_file(path, *, options=None, stats=None):
    stats = stats if stats is not None else Counter()
    suffix = re.sub(r"\W", "_", Path(path).name.removesuffix(".test.out"))
    return extract_events(
        trace_events(path, stats),
        suffix=suffix,
        options=options,
        stats=stats,
        source_name=Path(path).name,
    )


def extract_sql(sql_list, *, options=None, stats=None):
    def events():
        for sql in sql_list:
            if sql.strip().lower() == "reset_db":
                yield "reset", ""
            elif re.match(r"(?i)^\s*(forcedelete|delete_file)\b", sql):
                yield ("reset", "") if sql.split()[1:] == ["test.db"] else ("barrier", sql)
            else:
                yield "sql", sql

    return extract_events(events(), options=options, stats=stats)
