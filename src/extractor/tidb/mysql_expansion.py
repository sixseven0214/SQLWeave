import argparse
from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
import heapq
import json
import logging
from pathlib import Path
import re

import pymysql
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from .tidb_connection import DEFAULT_ROOT, TiDBServer
from .tidb_corpus import tree_for, suffix_sql, specimen, execute, write_corpus

VOLATILE_NAMES = {
    "RAND",
    "RANDOM",
    "RANDOM_BYTES",
    "UUID",
    "UUID_SHORT",
    "NOW",
    "SYSDATE",
    "CURRENT_TIMESTAMP",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "CURDATE",
    "CURTIME",
    "UTC_DATE",
    "UTC_TIME",
    "UTC_TIMESTAMP",
    "SLEEP",
    "BENCHMARK",
    "GET_LOCK",
    "RELEASE_LOCK",
    "RELEASE_ALL_LOCKS",
    "IS_FREE_LOCK",
    "IS_USED_LOCK",
    "LAST_INSERT_ID",
    "FOUND_ROWS",
    "ROW_COUNT",
    "CONNECTION_ID",
    "NEXTVAL",
    "SETVAL",
    "TIDB_CURRENT_TSO",
    "TIDB_LAST_TXN_INFO",
    "LOAD_FILE",
}
SYSTEM = {"mysql", "sys", "information_schema", "performance_schema", "metrics_schema", "mtr"}
OPTIMIZER_CONTROLS = {
    "optimizer_switch",
    "optimizer_trace",
    "optimizer_trace_features",
    "optimizer_prune_level",
    "optimizer_search_depth",
    "optimizer_trace_limit",
    "optimizer_trace_offset",
    "optimizer_trace_max_mem_size",
}
CHAIN_LIMITS = {
    "max_execution_time",
    "max_statement_time",
    "max_join_size",
    "sql_big_selects",
    "sql_select_limit",
    "sql_safe_updates",
    "tidb_snapshot",
    "tidb_read_staleness",
    "transaction_read_only",
    "max_sp_recursion_depth",
}


def content_key(obj):
    return hashlib.sha256(
        json.dumps(
            [obj["file_name"], obj["data_modify"], obj["data_retrieve"]], ensure_ascii=False
        ).encode()
    ).hexdigest()


def function_names(tree):
    return {
        str(n.name if isinstance(n, exp.Anonymous) else n.sql_name()).upper()
        for n in tree.walk()
        if isinstance(n, exp.Func)
    }


def code_words(sql):
    tokens = sqlglot.Dialect.get_or_raise("mysql").tokenize(sql)
    return " ".join(
        t.text
        for t in tokens
        if t.token_type
        not in {TokenType.STRING, TokenType.NATIONAL_STRING, TokenType.HEREDOC_STRING}
    )


@lru_cache(maxsize=8192)
def changes_connection_charset(sql):
    if not re.match(r"(?is)^\s*SET\b", sql):
        return False
    words = code_words(sql)
    return bool(
        re.match(r"(?is)^SET\s+(?:NAMES|CHARACTER\s+SET)\b", words)
        or re.search(
            r"(?i)\b(?:character_set_(?:client|connection|results)|collation_connection)\s*=", words
        )
    )


def permitted_query(sql):
    try:
        tree = tree_for(sql)
    except (ValueError, sqlglot.errors.SqlglotError):
        return False
    if not isinstance(tree, exp.Query) or function_names(tree) & VOLATILE_NAMES:
        return False
    if tree.find(
        exp.Parameter, exp.SessionParameter, exp.Into, exp.PropertyEQ, exp.Limit, exp.Offset
    ):
        return False
    if any(t.db and t.db.lower() != "test" for t in tree.find_all(exp.Table)):
        return False
    if tree.find(exp.GroupConcat, exp.JSONArrayAgg, exp.JSONObjectAgg) or function_names(tree) & {
        "GROUP_CONCAT",
        "JSON_ARRAYAGG",
        "JSON_OBJECTAGG",
        "JSON_ARRAY_AGG",
        "JSON_OBJECT_AGG",
    }:
        return False
    if any(n.args.get("locks") for n in tree.walk()):
        return False
    for window in tree.find_all(exp.Window):
        fn = window.this
        if window.args.get("alias") or window.args.get("spec"):
            return False
        if isinstance(fn, (exp.Count, exp.Min, exp.Max)) and not window.args.get("order"):
            continue
        if isinstance(fn, (exp.Rank, exp.DenseRank)) and window.args.get("order"):
            continue
        return False
    return True


def rewrite(sql, suffix):
    rendered = suffix_sql(sql, suffix)
    try:
        tree = tree_for(rendered)
    except (ValueError, sqlglot.errors.SqlglotError):
        return rendered
    for parameter in tree.find_all(exp.Parameter):
        name = parameter.this.name.lower()
        parameter.set("this", exp.Var(this=f"{name}_{suffix}"))
    return tree.sql(dialect="mysql")


@lru_cache(maxsize=8192)
def setup_statement(sql, suffix):
    text = sql.strip()
    words = code_words(text)
    if changes_connection_charset(text):
        raise ValueError("connection_charset_change")
    if re.search(r"(?i)\b(?:GLOBAL|PERSIST|PERSIST_ONLY|OUTFILE|DUMPFILE|LOAD_FILE)\b", words):
        raise ValueError("global_or_file_operation")
    if "/*!" in text:
        raise ValueError("executable_comment")
    if re.match(r"(?is)^(?:SHOW|DESC|DESCRIBE|HELP|CHECK\s+TABLE)\b", text):
        return None, "diagnostic_read"
    if re.match(r"(?is)^EXPLAIN\b", text) and not re.search(r"(?i)\bANALYZE\b", words):
        return None, "diagnostic_explain"
    if not re.match(
        r"(?is)^(?:CREATE\s+(?:TEMPORARY\s+)?(?:TABLE|VIEW|UNIQUE\s+INDEX|INDEX)|"
        r"ALTER\s+TABLE|DROP\s+(?:TEMPORARY\s+)?(?:TABLE|VIEW|INDEX)|"
        r"INSERT|REPLACE|UPDATE|DELETE|TRUNCATE|ANALYZE\s+TABLE|SET|"
        r"BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK|SAVEPOINT|RELEASE\s+SAVEPOINT)\b",
        text,
    ):
        raise ValueError("unsupported_setup_kind")
    try:
        tree = tree_for(text)
    except (ValueError, sqlglot.errors.SqlglotError):
        try:
            if len(sqlglot.parse(text, read="mysql")) != 1:
                raise ValueError("multiple_setup_statements")
        except sqlglot.errors.SqlglotError:
            pass
        from .tidb_corpus import ddl_target

        if not ddl_target(text):
            raise ValueError("setup_parse_error")
        return rewrite(text, suffix), None
    if any(t.db and t.db.lower() != "test" for t in tree.find_all(exp.Table)):
        raise ValueError("cross_database_setup")
    if isinstance(tree, exp.Set):
        targets = []
        for item in tree.expressions:
            target = item.this.this if isinstance(item.this, exp.EQ) else None
            name = (target.name if target is not None else "").lower()
            if str(item.args.get("kind", "")).upper() in {"GLOBAL", "PERSIST", "PERSIST_ONLY"}:
                raise ValueError("global_set")
            if (
                isinstance(target, exp.SessionParameter)
                and str(target.args.get("kind")).lower() == "global"
            ):
                raise ValueError("global_set")
            if name in CHAIN_LIMITS:
                raise ValueError("chain_limit_setting")
            targets.append(name)
        if targets and all(name in OPTIMIZER_CONTROLS for name in targets):
            return None, "mysql_optimizer_control"
        if any(name in OPTIMIZER_CONTROLS for name in targets):
            raise ValueError("mixed_optimizer_assignment")
    if function_names(tree) & VOLATILE_NAMES:
        if not isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
            allowed = {"CURRENT_TIMESTAMP", "NOW"}
            if not (
                isinstance(tree, exp.Create)
                and str(tree.args.get("kind")).upper() == "TABLE"
                and function_names(tree) & VOLATILE_NAMES <= allowed
                and not tree.find(exp.ComputedColumnConstraint)
            ):
                raise ValueError("volatile_schema_or_setup")
        if function_names(tree) & {
            "SLEEP",
            "BENCHMARK",
            "GET_LOCK",
            "RELEASE_LOCK",
            "RELEASE_ALL_LOCKS",
            "LOAD_FILE",
            "LAST_INSERT_ID",
            "NEXTVAL",
            "SETVAL",
        }:
            raise ValueError("stateful_setup_function")
    return rewrite(text, suffix), None


def query_structure(sql):
    tree = tree_for(sql)
    for node in list(tree.walk()):
        if isinstance(node, exp.Identifier):
            node.set("this", "id")
            node.set("quoted", False)
        elif isinstance(node, exp.Literal):
            node.set("this", "s" if node.is_string else "0")
    return tree.sql(dialect="mysql")


def query_features(sql):
    tree = tree_for(sql)
    features = {"function:" + name for name in function_names(tree)}
    for cls in (
        exp.Join,
        exp.With,
        exp.Union,
        exp.Intersect,
        exp.Except,
        exp.Group,
        exp.Having,
        exp.Distinct,
        exp.Window,
        exp.Subquery,
        exp.Case,
    ):
        if tree.find(cls):
            features.add(cls.__name__)
    return features


def baseline_info(path):
    keys, sources, structures, features = set(), set(), set(), set()
    with Path(path).open() as stream:
        for line in stream:
            obj = json.loads(line)
            keys.add(content_key(obj))
            sources.add(obj["file_name"])
            try:
                structures.add(query_structure(obj["data_retrieve"]))
                features.update(query_features(obj["data_retrieve"]))
            except (ValueError, sqlglot.errors.SqlglotError):
                pass
    return keys, sources, structures, features


def plan(source, baseline, dest, max_context=600, per_file=60, queries_per_context=6):
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(dest)
    old_keys, old_sources, old_structures, old_features = baseline_info(baseline)
    buckets, counts, examples = defaultdict(list), Counter(), {}
    seen = set()
    with Path(source).open() as stream:
        for index, line in enumerate(stream):
            obj = json.loads(line)
            name = str(obj.get("file_name") or f"unknown_{index}")
            context = obj.get("data_modify") or []
            if len(context) > max_context:
                counts["context_too_long"] += 1
                continue
            suffix = hashlib.sha256(("mysql/" + name).encode()).hexdigest()[:10]
            rewritten, omitted = [], []
            try:
                for position, sql in enumerate(context):
                    rendered, reason = setup_statement(sql, suffix)
                    if rendered is None:
                        omitted.append({"index": position, "reason": reason, "sql": sql})
                    else:
                        rewritten.append(rendered)
            except Exception as error:
                reason = str(error)[:80]
                counts["setup_filtered:" + reason] += 1
                examples.setdefault(reason, {"file": name, "sql": sql[:500]})
                continue
            count = 0
            for qi, query in enumerate(obj.get("data_retrieve_list") or [obj.get("data_retrieve")]):
                if not isinstance(query, str) or not permitted_query(query):
                    counts["query_filtered"] += 1
                    continue
                try:
                    query = rewrite(query, suffix)
                    candidate = specimen(rewritten, query, "mysql_" + name)
                    key = content_key(candidate)
                    if key in old_keys or key in seen:
                        counts["existing_or_duplicate"] += 1
                        continue
                    seen.add(key)
                    shape, features = query_structure(query), query_features(query)
                except Exception:
                    counts["rewrite_failed"] += 1
                    continue
                count += 1
                origin = {
                    "origin": "mysql",
                    "file": name,
                    "index": index,
                    "query_index": qi,
                    "omitted_setup": omitted,
                    "profile": "expanded_20261024",
                    "new_source": candidate["file_name"] not in old_sources,
                    "new_structure": shape not in old_structures,
                    "new_features": sorted(features - old_features),
                }
                priority = (
                    int(origin["new_structure"]),
                    len(origin["new_features"]),
                    int(hashlib.sha256(key.encode()).hexdigest()[:12], 16),
                )
                entry = (priority, key, candidate, origin)
                heap = buckets[name]
                if len(heap) < per_file:
                    heapq.heappush(heap, entry)
                elif entry[:2] > heap[0][:2]:
                    heapq.heapreplace(heap, entry)
                if count >= queries_per_context:
                    break
    names = sorted(buckets, key=lambda name: ("mysql_" + name in old_sources, name))
    queues = {name: sorted(buckets[name], reverse=True) for name in names}
    total = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("x") as out:
        for rank in range(per_file):
            for name in names:
                if rank < len(queues[name]):
                    _, _, obj, meta = queues[name][rank]
                    out.write(
                        json.dumps({"specimen": obj, "provenance": meta}, ensure_ascii=False) + "\n"
                    )
                    total += 1
    report = dict(
        counts=counts,
        candidates=total,
        sources=len(names),
        examples=examples,
        source=str(source),
        baseline=str(baseline),
        max_context=max_context,
        per_file=per_file,
        queries_per_context=queries_per_context,
    )
    Path(str(dest) + ".plan.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def candidates(path, offset=0, limit=None):
    with Path(path).open() as stream:
        for index, line in enumerate(stream):
            if index < offset:
                continue
            if limit is not None and index >= offset + limit:
                break
            record = json.loads(line)
            if not permitted_query(record["specimen"]["data_retrieve"]):
                yield None, {**record["provenance"], "reason": "query_profile_filter"}
                continue
            yield record["specimen"], record["provenance"]


def verify_expansion(server, obj, timeout=4, max_rows=10000):
    with server.connect(timeout) as admin, admin.cursor() as cursor:
        cursor.execute("DROP DATABASE IF EXISTS test")
        cursor.execute("CREATE DATABASE test")
    connection = server.connect(timeout, "test")
    try:
        cursor = connection.cursor(pymysql.cursors.SSCursor)
        cursor.execute(f"SET SESSION max_execution_time={timeout * 1000}")
        for index, sql in enumerate(obj["data_modify"]):
            try:
                execute(cursor, sql, max_rows)
            except Exception as error:
                raise ValueError(f"setup[{index}]: {error}") from error
        connection.commit()
        outcomes = []
        for _ in range(2):
            cursor.execute(obj["data_retrieve"])
            if cursor.description is None:
                raise ValueError("query has no output columns")
            rows = cursor.fetchmany(max_rows + 1)
            if len(rows) > max_rows:
                raise ValueError(f"result exceeds {max_rows} rows")
            outcomes.append(Counter(rows))
        if outcomes[0] != outcomes[1]:
            raise ValueError("original query is unstable across repeated reads")
    finally:
        connection.close()


def curate(source, dest):
    source, dest = Path(source), Path(dest)
    report = json.loads(Path(str(source) + ".report.json").read_text())
    if report["status"] != "complete":
        raise ValueError("curation requires a complete replayed corpus")
    proofs = (
        [report]
        if report.get("verification")
        else [
            json.loads(Path(str(p) + ".report.json").read_text()) for p in report.get("inputs", [])
        ]
    )
    if not proofs or any(
        p.get("status") != "complete" or p.get("verification") != "fresh_schema_commit_two_reads"
        for p in proofs
    ):
        raise ValueError("curation requires completed two-read verification reports")
    paths = [dest, Path(str(dest) + ".provenance.jsonl"), Path(str(dest) + ".report.json")]
    if any(p.exists() for p in paths):
        raise FileExistsError(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    versions = report.get("versions") or [report["version"]]
    if len(set(versions)) != 1:
        raise ValueError("curation requires matching replay versions")
    result = dict(
        status="running",
        version=versions[0],
        storage="unistore",
        source=str(source),
        source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        profile="expanded_20261024",
        verification="fresh_schema_commit_two_reads",
        curation="current_query_policy_without_replaying_accepted_rows",
    )
    counts, by_file, excluded = Counter(), Counter(), []
    paths[2].write_text(json.dumps(result, indent=2))
    try:
        with source.open() as rows, Path(
            str(source) + ".provenance.jsonl"
        ).open() as meta, dest.open("x") as output, paths[1].open("x") as provenance:
            for line in rows:
                obj, origin_line = json.loads(line), meta.readline()
                origin = json.loads(origin_line)
                reason = (
                    "connection_charset_change"
                    if any(changes_connection_charset(sql) for sql in obj["data_modify"])
                    else (
                        "current_query_policy"
                        if not permitted_query(obj["data_retrieve"])
                        else None
                    )
                )
                if reason:
                    counts["filtered"] += 1
                    excluded.append(
                        dict(
                            key=content_key(obj),
                            origin=origin,
                            query=obj["data_retrieve"],
                            reason=reason,
                        )
                    )
                    continue
                output.write(line)
                provenance.write(origin_line)
                counts["accepted"] += 1
                by_file[origin["file"]] += 1
            if meta.readline():
                raise ValueError("extra provenance rows")
        result["status"] = "complete"
    except BaseException:
        result["status"] = "interrupted"
        raise
    finally:
        result.update(counts=dict(counts), accepted_by_file=dict(by_file), excluded=excluded)
        paths[2].write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def seal_prefix(plan_path, dest, offset, planned_limit):
    dest = Path(dest)
    report_path = Path(str(dest) + ".report.json")
    report = json.loads(report_path.read_text())
    if report["status"] != "interrupted":
        raise ValueError("only a cleanly interrupted scan can be sealed")
    scanned = sum(report["counts"].get(k, 0) for k in ("accepted", "rejected", "filtered"))
    if scanned > planned_limit:
        raise ValueError("prefix exceeds its planned range")
    expected = {}
    for record, origin in candidates(plan_path, offset, scanned):
        if record is not None:
            expected[content_key(record)] = origin
    by_file, rows = Counter(), 0
    with dest.open() as source, Path(str(dest) + ".provenance.jsonl").open() as meta:
        for line in source:
            obj, origin = json.loads(line), json.loads(meta.readline())
            if content_key(obj) not in expected or expected[content_key(obj)] != origin:
                raise ValueError("output does not match its counted input prefix")
            by_file[origin["file"]] += 1
            rows += 1
        if meta.readline():
            raise ValueError("provenance length mismatch")
    if rows != report["counts"].get("accepted", 0) or dict(by_file) != report["accepted_by_file"]:
        raise ValueError("checkpoint counts do not match output rows")
    archive = Path(str(dest) + ".interrupted.json")
    with archive.open("x") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    report.update(
        status="complete",
        input_scan="sealed_partial_prefix",
        verification="fresh_schema_commit_two_reads",
        profile="expanded_20261024",
        candidate_plan=str(plan_path),
        candidate_offset=offset,
        candidate_limit=scanned,
        original_candidate_limit=planned_limit,
        resume_offset=offset + scanned,
    )
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def main():
    parser = argparse.ArgumentParser(
        description="Select and validate additional MySQL samples for TiDB."
    )
    parser.add_argument("action", choices=["plan", "replay", "seal-prefix", "curate"])
    parser.add_argument("--source", default="corpora/mysql.jsonl")
    parser.add_argument("--baseline", default=str(DEFAULT_ROOT / "corpus/tidb_specimens.jsonl"))
    parser.add_argument("--plan")
    parser.add_argument("--dest")
    parser.add_argument("--max-context", type=int, default=600)
    parser.add_argument("--per-file", type=int, default=60)
    parser.add_argument("--queries-per-context", type=int, default=6)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=4000)
    parser.add_argument("--timeout", type=int, default=4)
    args = parser.parse_args()
    if (
        min(args.max_context, args.per_file, args.queries_per_context, args.limit, args.timeout)
        <= 0
        or args.offset < 0
    ):
        parser.error("budgets must be positive and offset nonnegative")
    logging.getLogger("sqlglot").setLevel(logging.ERROR)
    if args.action != "curate" and not args.plan:
        parser.error("--plan required")
    if args.action == "plan":
        r = plan(
            args.source,
            args.baseline,
            args.plan,
            args.max_context,
            args.per_file,
            args.queries_per_context,
        )
        print(json.dumps({k: r[k] for k in ("candidates", "sources", "counts")}), flush=True)
    elif args.action == "curate":
        if not args.dest:
            parser.error("--dest required")
        print(json.dumps(curate(args.source, args.dest)["counts"]), flush=True)
    elif args.action == "seal-prefix":
        if not args.dest:
            parser.error("--dest required")
        print(json.dumps(seal_prefix(args.plan, args.dest, args.offset, args.limit)), flush=True)
    else:
        if not args.dest:
            parser.error("--dest required for replay")
        with TiDBServer() as server:
            r = write_corpus(
                candidates(args.plan, args.offset, args.limit),
                server,
                args.dest,
                args.timeout,
                10000,
                args.limit,
                verify_fn=verify_expansion,
            )
        r.update(
            profile="expanded_20261024",
            verification="fresh_schema_commit_two_reads",
            candidate_plan=str(args.plan),
            candidate_offset=args.offset,
            candidate_limit=args.limit,
        )
        Path(str(args.dest) + ".report.json").write_text(
            json.dumps(r, ensure_ascii=False, indent=2)
        )
        print(r["counts"], flush=True)


if __name__ == "__main__":
    main()
