import argparse
import json
import os
import random
import re
from pathlib import Path
from typing import List
import sqlglot
import logging
from .mysql_connection import MySQLServer, MySQLConnection
from src.Transformer import add_outer_aliases_only, SQLParseSkip as AliasSQLParseSkip
from src.extractor.specimen import Specimen


class SQLParseSkip(Exception):
    pass


def mysql_name_with_suffix(name: str, suffix: str) -> str:
    name = name.strip()

    ignore = {
        "mysql",
        "information_schema",
        "performance_schema",
        "sys",
    }

    raw = name.strip("`").strip('"').strip("'")

    if raw.lower() in ignore:
        return name

    if name.startswith("`") and name.endswith("`"):
        return f"`{raw}_{suffix}`"

    return f"{raw}_{suffix}"


def name_with_suffix(name: str, suffix: str) -> str:
    nameStrPart = name.strip('"').strip("'")
    if (
        nameStrPart == "sqlite_master"
        or nameStrPart == "sqlite_temp_master"
        or nameStrPart == "sqlite_schema"
        or nameStrPart == "sqlite_temp_schema"
        or nameStrPart == "sqlite_stat1"
        or nameStrPart.endswith("_segdir")
    ):
        return name

    if name.startswith('"') and name.endswith('"') or name.startswith("'") and name.endswith("'"):
        return f'"{name[1:-1]}_{suffix}"'
    else:
        return f"{name}_{suffix}"


def format_table_suffix_mysql(query: str, suffix: str) -> str:
    query = query.strip()

    logger = logging.getLogger(__name__)
    if query.upper().startswith("DROP TABLES"):
        query = "DROP TABLE" + query[len("DROP TABLES") :]
    if "ALTER TABLE" in query:
        pattern1 = (
            r'ALTER\s+TABLE\s+("[^"]+"|\'[^\']+\'|\S+)\s+RENAME\s+TO\s+("[^"]+"|\'[^\']+\'|\S+);'
        )
        pattern2 = r'ALTER\s+TABLE\s+("[^"]+"|\'[^\']+\'|\S+)'
        mathch_alter = re.search(pattern2, query, re.IGNORECASE)
        if mathch_alter:
            table_name = mathch_alter.group(1)
            match_rename = re.search(pattern1, query, re.IGNORECASE)
            if match_rename:
                new_table_name = match_rename.group(2)
                return query.replace(table_name, name_with_suffix(table_name, suffix), 1).replace(
                    new_table_name, name_with_suffix(new_table_name, suffix), 1
                )
            else:
                return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif query.upper().startswith("UPDATE") or (
        query.upper().startswith("WITH") and "UPDATE" in query.upper()
    ):
        pattern = r'UPDATE\s+(?:OR\s+\w+\s+)?("[^"]+"|\'[^\']+\'|\S+)'
        match_update = re.search(pattern, query, re.IGNORECASE)
        if match_update:
            with_part = query[: query.upper().find("UPDATE")] + "SELECT MEANINGLESSEND"

            table_name = match_update.group(1)
            if with_part:
                return format_table_suffix_mysql(with_part, suffix)[:-21] + query[
                    match_update.start() :
                ].replace(table_name, name_with_suffix(table_name, suffix), 1)
            return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif query.upper().startswith("REPLACE") or (
        query.upper().startswith("WITH")
        and "REPLACE" in query.upper()
        and "INSERT OR REPLACE" not in query.upper()
    ):
        pattern = r'REPLACE\s+INTO\s+("[^"]+"|\'[^\']+\'|[\w\.]+)'
        match_replace = re.search(pattern, query, re.IGNORECASE)
        if match_replace:
            with_part = query[: query.upper().find("REPLACE")] + "SELECT MEANINGLESSEND"
            table_name = match_replace.group(1)
            if with_part:
                return format_table_suffix_mysql(with_part, suffix)[:-21] + query[
                    match_replace.start() :
                ].replace(table_name, name_with_suffix(table_name, suffix), 1)
            return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif query.startswith("CREATE INDEX") or query.startswith("CREATE UNIQUE INDEX"):
        pattern = r'CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?("[^"]+"|\'[^\']+\'|[\w\.]+)\s+ON\s+("[^"]+"|\'[^\']+\'|[\w\.]+)'
        match = re.search(pattern, query, re.IGNORECASE)
        if match and "." in match.group(1):
            index_name = match.group(1)
            table_name = match.group(2)
            new_index_name = name_with_suffix(index_name, suffix)
            new_table_name = name_with_suffix(table_name, suffix)

            def replace_group(text, group_span, replacement):
                return text[: group_span[0]] + replacement + text[group_span[1] :]

            query = replace_group(query, match.span(1), new_index_name)
            match_after_index = re.search(pattern, query, re.IGNORECASE)
            if match_after_index:
                query = replace_group(query, match_after_index.span(2), new_table_name)
            return query
        else:
            index_name = match.group(1)
            new_index_name = name_with_suffix(index_name, suffix)
            query = query.replace(index_name, new_index_name, 1)

    try:
        tree = sqlglot.parse_one(query, read="mysql")
    except sqlglot.ParseError as e:
        logger.warning(f"[SQLGLOT_PARSE_ERROR_FORMAT] {query}\n{e}")
        raise SQLParseSkip()

    except Exception as e:
        logger.critical(f"[SQLGLOT_CRASH_FORMAT] {query}\n{e}")
        raise SQLParseSkip()

    for node in tree.walk():
        if isinstance(node, sqlglot.exp.Table):
            table_name = node.this

            if table_name is None:
                continue

            table_name_str = str(table_name)

            db = node.args.get("db")
            if db and str(db).strip("`").lower() in {
                "mysql",
                "information_schema",
                "performance_schema",
                "sys",
            }:
                continue

            node.set("this", mysql_name_with_suffix(table_name_str, suffix))

        if isinstance(node, sqlglot.exp.Column):
            table = node.args.get("table")
            if table:
                node.set("table", mysql_name_with_suffix(str(table), suffix))

    try:
        return tree.sql(dialect="mysql")
    except Exception as e:
        logger.critical(f"[SQLGLOT_GENERATE_ERROR] {query}\n{e}")
        raise SQLParseSkip()


def get_sql_type_mysql(sql: str) -> str:
    raw = sql.strip()
    upper = raw.upper()

    if "reset_db" in raw:
        return "reset"

    try:
        parsed = sqlglot.parse_one(raw, read="mysql")
    except sqlglot.ParseError as e:
        logger = logging.getLogger(__name__)
        logger.warning(f"[SQLGLOT_PARSE_ERROR] {raw}\n{e}")

        if upper.startswith("CREATE"):
            return "CREATE"
        if upper.startswith("ALTER"):
            return "ALTER"
        if upper.startswith("DROP"):
            return "DROP"
        if upper.startswith("INSERT"):
            return "INSERT"
        if upper.startswith("UPDATE"):
            return "UPDATE"
        if upper.startswith("DELETE"):
            return "DELETE"
        if upper.startswith("SELECT"):
            return "SELECT"
        if upper.startswith("SHOW"):
            return "SHOW"
        if upper.startswith("EXPLAIN"):
            return "EXPLAIN"
        if upper.startswith("ANALYZE"):
            return "ANALYZE"
        return "OTHER"

    if isinstance(parsed, sqlglot.expressions.Select):
        return "SELECT"
    if isinstance(parsed, sqlglot.expressions.Insert):
        return "INSERT"
    if isinstance(parsed, sqlglot.expressions.Update):
        return "UPDATE"
    if isinstance(parsed, sqlglot.expressions.Delete):
        return "DELETE"
    if isinstance(parsed, sqlglot.expressions.Create):
        return "CREATE"
    if isinstance(parsed, sqlglot.expressions.Drop):
        return "DROP"
    if (
        isinstance(parsed, sqlglot.expressions.Union)
        or isinstance(parsed, sqlglot.expressions.Intersect)
        or isinstance(parsed, sqlglot.expressions.Except)
    ):
        return "SELECT"

    return type(parsed).__name__.upper()


def should_skip_modify(sql):

    upper = sql.upper().strip()

    skip_prefix = [
        "CALL MTR.",
        "CREATE USER",
        "ALTER USER",
        "DROP USER",
        "RENAME USER",
        "GRANT ",
        "REVOKE ",
        "SET GLOBAL",
        "SET PERSIST",
        "INSTALL PLUGIN",
        "UNINSTALL PLUGIN",
        "CREATE TABLESPACE",
        "ALTER TABLESPACE",
        "DROP TABLESPACE",
    ]

    return any(upper.startswith(x) for x in skip_prefix)


def specimens_builder_mysql(
    sql_list: List[str],
    mysql_conn,
    error_log_path: str | Path = "mysql_execute_errors.log",
) -> List[Specimen]:
    specimen_list = []

    test_context = []
    retrieve_set = set()
    current_specimen = Specimen(specimen_json=None)

    logger = logging.getLogger(__name__)
    error_log_path = Path(error_log_path)
    success_sql_num = 0
    error_sql_num = 0

    with error_log_path.open("a", encoding="utf-8") as error_log:
        for single_sql in sql_list:
            single_sql = single_sql.strip()
            if not single_sql:
                continue

            if should_skip_modify(single_sql):
                logger.info(f"[SKIP_SQL_BAD_SQL] {single_sql}")
                continue

            try:
                sql_type = get_sql_type_mysql(single_sql)
            except Exception as e:
                logger.warning(f"[SQL_TYPE_ERROR] {single_sql}: {e}")
                error_log.write("=" * 80 + "\n")
                error_log.write("[SQL_TYPE_ERROR]\n")
                error_log.write(f"SQL:\n{single_sql}\n")
                error_log.write(f"ERROR:\n{e}\n")
                error_sql_num += 1
                continue

            result = None
            if sql_type in {"SELECT"}:
                try:
                    single_sql_with_alias = add_outer_aliases_only(single_sql, db_type="mysql")
                    if single_sql_with_alias is False:
                        single_sql_with_alias = single_sql
                    result = mysql_conn.execute_query(single_sql_with_alias)
                except (SQLParseSkip, AliasSQLParseSkip):
                    continue
            else:
                result = mysql_conn.execute_query(single_sql)

            if result.get("status") != "ok":
                error_sql_num += 1

                error_log.write("=" * 80 + "\n")
                error_log.write("[MYSQL_EXECUTE_ERROR]\n")
                error_log.write(f"SQL_TYPE: {sql_type}\n")
                error_log.write(f"SQL:\n{single_sql}\n")
                error_log.write(f"ERROR_TYPE: {result.get('error_type')}\n")
                error_log.write(f"ERROR:\n{result.get('error')}\n")
                error_log.write(f"FULL_RESULT:\n{result}\n")

                logger.warning(
                    f"[MYSQL_EXECUTE_ERROR] {sql_type}: {single_sql} "
                    f"error={result.get('error')}"
                )
                continue
            success_sql_num += 1

            if sql_type in {"SELECT"}:
                current_specimen.add_data_retrieve(single_sql_with_alias)
            elif sql_type in {
                "CREATE",
                "UPDATE",
                "DELETE",
                "DROP",
                "ALTER",
                "REPLACE",
                "TRUNCATE",
                "ANALYZE",
                "OPTIMIZE",
            }:
                if (
                    current_specimen.data_retrieve_list
                    and len(current_specimen.data_retrieve_list) > 0
                ):
                    current_specimen.set_data_modify(list(test_context))
                    specimen_list.append(current_specimen)
                    current_specimen = Specimen(specimen_json=None)

                test_context.append(single_sql)

            elif sql_type in {
                "reset",
            }:
                if (
                    current_specimen.data_retrieve_list
                    and len(current_specimen.data_retrieve_list) > 0
                ):
                    current_specimen.set_data_modify(list(test_context))
                    specimen_list.append(current_specimen)
                test_context.clear()
                current_specimen = Specimen(specimen_json=None)

            else:

                test_context.append(single_sql)

    if current_specimen.data_retrieve_list:
        current_specimen.set_data_modify(list(test_context))
        specimen_list.append(current_specimen)

    if len(specimen_list) > 100:
        random.shuffle(specimen_list)
        return specimen_list[:100]

    return specimen_list


def remove_mysqltest_delimiter(sql):
    sql = sql.rstrip()

    for d in ("$$", "||", "//", "\\\\", "$", "/", "|", ";"):
        if sql.endswith(d):
            return sql[: -len(d)].rstrip()

    return sql.strip()


def split_result_file(path: Path) -> List[str]:

    SQL_START = {
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "CREATE",
        "ALTER",
        "DROP",
        "TRUNCATE",
        "REPLACE",
        "WITH",
        "CALL",
        "SET",
        "SHOW",
        "DESC",
        "DESCRIBE",
        "EXPLAIN",
        "ANALYZE",
        "OPTIMIZE",
        "REPAIR",
        "CHECK",
        "BEGIN",
    }

    SQL_DELIMITER = ("//", "||", "$$", "\\\\", "$", ";", "|", "/")

    lines = path.read_text(errors="ignore").splitlines()

    sql_list = []
    current = []
    collecting = False
    in_Begin_block = False
    skip_next = False

    for line in lines:
        if "key (n1, n2, n3, n4)" in line:
            pass
        if "ALTER TABLE t1 ADD Column new_col int not null" in line:
            pass

        stripped = line.strip()
        upper = stripped.upper()

        if not stripped:
            continue

        if upper.startswith("CALL MTR."):
            continue

        if stripped.startswith("#"):
            continue

        if stripped.startswith("End of "):
            continue

        if stripped in {
            "Warnings:",
        }:
            continue

        if stripped.startswith(("Warning\t", "Note\t", "ERROR ")):
            continue

        if collecting:
            current.append(line)
            if stripped.endswith(SQL_DELIMITER):

                if in_Begin_block:

                    keyWorld = remove_mysqltest_delimiter(stripped).upper()
                    if keyWorld == "END":
                        in_Begin_block = False
                        sql = "\n".join(current).strip()
                        if sql:
                            sql_list.append(remove_mysqltest_delimiter(sql))
                        current = []
                        collecting = False
                else:
                    sql = "\n".join(current).strip()

                    if sql:
                        sql_list.append(remove_mysqltest_delimiter(sql))

                    current = []
                    collecting = False
            else:
                keyWord = stripped.upper()
                if keyWord == "BEGIN" or keyWord == "FOR EACH ROW BEGIN":
                    in_Begin_block = True
                elif keyWord == "END":
                    in_Begin_block = False
            continue

        first_word = stripped.split(None, 1)[0].upper()

        if first_word not in SQL_START:
            continue
        elif stripped.endswith(SQL_DELIMITER) and not in_Begin_block:

            sql_list.append(remove_mysqltest_delimiter(stripped))
            continue
        else:
            if upper == "BEGIN" or upper == "FOR EACH ROW BEGIN":
                in_Begin_block = True
            current.append(line)
            collecting = True

    if current:
        sql = "\n".join(current).strip()
        if sql:
            sql_list.append(remove_mysqltest_delimiter(sql))
    return sql_list


def result_file_to_sql_list(result_file: Path):

    raw_queries = split_result_file(result_file)
    sql_list = []

    suffix = result_file.parent.name.replace("-", "_").replace(".", "_")

    for q in raw_queries:

        q = q.strip()

        if not q:
            continue

        if "reset_db" in q:
            continue

        try:

            q2 = format_table_suffix_mysql(q, suffix)

            sql_list.append(q2)

        except SQLParseSkip:

            logging.getLogger(__name__).warning(f"[SKIP_SQL] {result_file}: {q}")

        except Exception as e:

            logging.getLogger(__name__).critical(f"[FORMAT_ERROR] {result_file}: {q}\n{e}")

    return sql_list


def extract_from_one_result_file(result_file: Path, mysql_conn) -> List[Specimen]:
    sql_list = result_file_to_sql_list(result_file)
    return specimens_builder_mysql(sql_list, mysql_conn)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--src",
        required=True,
        help="Folder containing per-test output dirs, each with result.sql",
    )

    parser.add_argument(
        "--dest",
        default="mysql_specimens.jsonl",
        help="Output jsonl file",
    )

    parser.add_argument(
        "--jump",
        type=int,
        default=0,
        help="Number of result.sql files to skip from the start",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process first N result.sql files",
    )

    parser.add_argument("--mysql-build-dir", required=True)

    args = parser.parse_args()

    src = Path(args.src).resolve()
    dest = Path(args.dest).resolve()

    if not src.is_dir():
        parser.error(f"input directory does not exist: {src}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    result_files = sorted(src.rglob("result.sql"))
    if not result_files:
        parser.error(f"no result.sql files found under {src}")

    result_files = result_files[args.jump :]
    if args.limit is not None:
        result_files = result_files[: args.limit]

    total_specimens = 0
    total_files = 0
    failed_files = 0
    status_path = dest.with_name(dest.name + ".status.jsonl")
    with dest.open("w", encoding="utf-8") as f, status_path.open("w", encoding="utf-8") as statuses:
        for result_file in result_files:
            test_name = result_file.parent.name
            server = MySQLServer(build_dir=args.mysql_build_dir, keep_tmp=True)
            mysql_conn = None
            record = {"file_name": test_name, "source_query_file": str(result_file)}
            try:
                server.start()
                mysql_conn = MySQLConnection(server)
                mysql_conn.connect()
                mysql_conn.reset_db()
                specimens = extract_from_one_result_file(result_file, mysql_conn)
                for specimen in specimens:
                    obj = specimen.to_json()
                    obj["file_name"] = test_name
                    obj["source_query_file"] = str(result_file.relative_to(src))
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                f.flush()
                total_specimens += len(specimens)
                total_files += 1
                record.update(
                    status="OK" if specimens else "NO_SAMPLES", specimen_count=len(specimens)
                )
                print(f"[{record['status']}] {test_name}: {len(specimens)} specimens")
            except Exception as exc:
                failed_files += 1
                record.update(status="FAILED", error_type=type(exc).__name__, error=str(exc))
                print(f"[FAILED] {result_file}: {exc}")
            finally:
                try:
                    if mysql_conn is not None:
                        mysql_conn.close()
                finally:
                    try:
                        if record.get("status") != "OK" and server.errlog.exists():
                            error_dir = dest.with_name(dest.name + ".errors")
                            error_dir.mkdir(parents=True, exist_ok=True)
                            error_file = error_dir / f"{test_name}.mysqld.err"
                            error_file.write_text(server.errlog.read_text(errors="replace"))
                            record["server_error_log"] = str(error_file)
                    finally:
                        server.keep_tmp = False
                        server.stop()
                        statuses.write(json.dumps(record, ensure_ascii=False) + "\n")
                        statuses.flush()

    print(f"failed_files={failed_files}")
    print(f"status_file={status_path}")
    print(f"processed_files={total_files}")
    print(f"total_specimens={total_specimens}")
    print(f"dest={dest}")


if __name__ == "__main__":
    main()
