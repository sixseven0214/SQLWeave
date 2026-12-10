# SQLWeave

SQLWeave checks whether a database returns the same rows for an original query and a transformed query. It combines queries from regression tests, runs them in a shared database context and compares the results, including the number of times each row occurs. It supports SQLite, MySQL, MariaDB, TiDB and DuckDB.

We wrote the original metamorphic testing engine and the initial MySQL and SQLite corpus builders. OpenAI Codex helped us implement the TiDB, MariaDB, and DuckDB builders using those as references. Codex also helped us anonymize and package the source for review, verify the MySQL example, and run the regression tests.

## Install

Run these commands from the repository root on Linux with Python 3.12. The version variable lets pip build the exact SQLGlot source revision used in the experiments.

```sh
python3.12 -m venv ../sqlweave-venv
. ../sqlweave-venv/bin/activate
SETUPTOOLS_SCM_PRETEND_VERSION=30.17.1.dev51 python -m pip install -r requirements.txt
```

SQLite uses Python's built-in `sqlite3` module. For DuckDB, also install its Python runtime and timezone data.

```sh
python -m pip install duckdb==2.0.0 pytz==2026.5
```

## Try MySQL

Set `MYSQL_BUILD_DIR` to the root of your MySQL binary distribution or CMake build. This example runs three samples from the paper corpus in one context. They filter an integer column, read an integer pair and return binary values as hexadecimal strings. The command creates a fresh directory under `/tmp` for the results and the server socket.

```sh
run_dir=$(mktemp -d /tmp/sqlweave.XXXXXX)
cat > "$run_dir/mysql-example.jsonl" <<'JSONL'
{"file_name":"multi_statement","data_modify":["DROP TABLE IF EXISTS t1_multi_statement","CREATE TABLE t1_multi_statement (i INT)","INSERT INTO t1_multi_statement VALUES (1)","INSERT INTO t1_multi_statement VALUES (2), (3), (4)"],"data_retrieve":"","data_retrieve_list":["SELECT * FROM t1_multi_statement WHERE i = 1","SELECT * FROM t1_multi_statement WHERE i = 2"]}
{"file_name":"table_value_constructor","data_modify":["CREATE TABLE t0_table_value_constructor (a INT, b INT)","INSERT INTO t0_table_value_constructor VALUES (1, 10)"],"data_retrieve":"","data_retrieve_list":["SELECT * FROM t0_table_value_constructor"]}
{"file_name":"type_binary","data_modify":["CREATE TABLE t1_type_binary (s1 BINARY(3))","INSERT INTO t1_type_binary VALUES (x'61'), (x'6120'), (x'612020')"],"data_retrieve":"","data_retrieve_list":["SELECT HEX(s1) AS col1 FROM t1_type_binary"]}
JSONL
python -m src.run_experiment --db mysql --mysql-build-dir "$MYSQL_BUILD_DIR" \
  --specimens "$run_dir/mysql-example.jsonl" --output "$run_dir/run" \
  --sample-count 3 --contexts-per-batch 1 --max-rounds 1 \
  --repeats-per-context 6 --max-iterations 2 --seed 7 --evaluate
cat "$run_dir/run/evaluation/summary.json"
```

On MySQL 26.10.0-er, this example completed 12 comparisons with different SQL text and equal results (`changed_comparisons` and `equivalent` both 12).

In the summary, `successful_comparisons` counts pairs for which both queries completed without an SQL error. `changed_comparisons` counts such pairs with different SQL text. When the oracle flags a difference, `evaluation/candidates.jsonl` points to the queries, their context and their observed results. Each record needs review. The current round's SQL log is in `logs/sql/sql.log`.

## Use the paper corpora

Open the [Zenodo corpus download page][corpus] and download the archive for your database along with `SHA256SUMS`. Each JSONL record contains a setup sequence in `data_modify` and the queries that use it in `data_retrieve_list`. The MariaDB, TiDB and DuckDB archives include both native samples and samples adapted from MySQL.

| Corpus | Samples | Query entries | Archive |
| --- | ---: | ---: | --- |
| SQLite | 7,211 | 21,152 | `sqlite.jsonl.gz` |
| MySQL | 12,349 | 44,778 | `mysql.jsonl.gz` |
| MariaDB | 2,457 | 2,457 | `mariadb.jsonl.gz` |
| TiDB | 3,592 | 3,592 | `tidb.jsonl.gz` |
| DuckDB | 10,245 | 10,245 | `duckdb.jsonl.gz` |

To extract the same three samples from the frozen MySQL corpus, place `mysql.jsonl.gz` and `SHA256SUMS` in `../corpora/` and run the following from the repository root.

```sh
(cd ../corpora && sha256sum --check --ignore-missing SHA256SUMS) &&
  gzip -dc ../corpora/mysql.jsonl.gz | sed -n -e '4810p' -e '10762p' -e '11190p' > ../corpora/mysql-example.jsonl
```

Use `../corpora/mysql-example.jsonl` as `--specimens` in the example above. To sample from the full corpus, decompress the archive with `gzip -dk ../corpora/mysql.jsonl.gz` and pass `../corpora/mysql.jsonl` instead. When sampling from the full regression suites, use an unprivileged OS account in a disposable environment because some samples perform file operations or manage database accounts.

The corpora draw on upstream regression tests from [SQLite](https://sqlite.org/src/), [MySQL](https://github.com/mysql/mysql-server), [MariaDB](https://github.com/MariaDB/server/tree/mariadb-11.8.9), [TiDB](https://github.com/pingcap/tidb/tree/v8.5.8) and [DuckDB](https://github.com/duckdb/duckdb/tree/v2.0.0).

## Database engines

Use the same command with the matching `--db`, decompressed corpus and a new `--output`. The runner starts its own database instance or worker. For server backends, use a short, new scratch path such as `--workdir /tmp/sqlweave-run01` so the Unix socket fits.

| Engine | Additional setup or argument |
| --- | --- |
| SQLite | Use the built-in `sqlite3` module. |
| MySQL | Pass `--mysql-build-dir /path/to/mysql` for a binary distribution or CMake build containing `mysqld`. |
| MariaDB | Pass `--mariadb-basedir /path/to/mariadb` for a distribution with `bin/mariadbd` and `scripts/mariadb-install-db`. Allow 10 GiB of free space on the work disk. |
| TiDB | Pass `--tidb-binary /path/to/tidb-server` for a build with UniStore support. Allow 10 GiB of free space on the work disk. |
| DuckDB | Install the Python dependencies above. To select another build, pass `--duckdb-python` with the directory containing the `duckdb` package. |

Use `--sample-count` to choose how many distinct source files contribute to a context (default 20). Use `--duration-seconds` for a time budget checked between operations. Add `--no-query-composition` to run the paper's single-query ablation. Run `python -m src.run_experiment --help` for the remaining controls.

## Build a corpus

If you already have the corpus JSONL, you can use it directly. To extract a new corpus from a database's own tests, invoke the following modules with `python -m`. Each has a `--help` entry.

| Engine | Inputs and commands |
| --- | --- |
| SQLite | Collect traces with `src.extractor.sqlite_trace --tests TEST_DIR --fixture TESTFIXTURE --out TRACES`. Then use `src.extractor.extractor --src TRACES --dest sqlite.jsonl`. |
| MySQL | Run `src.extractor.mysql.collect_queries --tests MYSQL_TEST_DIR --build MYSQL_BUILD --out TRACES`, then `src.extractor.mysql.mysql_extractor --src TRACES --mysql-build-dir MYSQL_BUILD --dest mysql.jsonl`. Collection requires the MySQL test runner and its Perl dependencies. |
| MariaDB | Use `src.extractor.mariadb.mariadb_corpus` with `native` for MariaDB tests, `mysql` for MySQL JSONL or `merge` to combine validated outputs. |
| TiDB | Use `src.extractor.tidb.tidb_corpus` with `native --test-dir TIDB_SOURCE/tests/integrationtest/t`, `mysql` or `merge`. The `src.extractor.tidb.mysql_expansion` module selects and validates additional MySQL samples. |
| DuckDB | Use `src.extractor.duckdb.duckdb_corpus` with `native --test-dir DUCKDB_SOURCE/test/sql` for SQLLogicTest files, `mysql` for MySQL JSONL or `merge` for validated outputs. |

Run the regression tests with `python -m unittest discover -s src/tests` from the repository root.

[corpus]: https://zenodo.org/records/24976303?preview=1&token=eyJhbGciOiJIUzUxMiJ9.eyJpZCI6IjNlOGE0YzNkLTFmNjctNDkzNy1iZGU1LTIyODAzZjQ5ZWNiNiIsImRhdGEiOnt9LCJyYW5kb20iOiIxMDJkNzU4ZmJlMjU4NmNkZmNkMGFhMTM1M2NiZjNiMCJ9.HT2Ywem37Z0TBxN3kX69iGINOEnsLfUu5OhMUVwG17vQuOJq823tenEKQtqYuKf5A7LNa2MuCvLZrHANLhmFOA

## Reported bugs

To preserve anonymity during double-blind review, each entry below links to an anonymized version of the corresponding upstream bug report. The report text comes from the original submission. We omit identifying information and direct links to the original reports.

SQLWeave reported 58 bugs across five databases. The table records their status in the November 2026 evaluation. A *Logic* bug produces incorrect results. An *Error* affects SQL validation or execution. Of the 53 reports that developers confirmed, 22 had a repair commit (`fixed`, including repairs in open pull requests) and 31 are listed as `confirmed`. The remaining five awaited confirmation (`pending`).

| Database | Bug type | Status | Report | Description |
| --- | --- | --- | --- | --- |
| MySQL | Logic | confirmed | [MySQL-01](reports/mysql-01.md) | `DISTINCT` and `CASE` give incorrect relevance scores for a full-text search. |
| MySQL | Logic | confirmed | [MySQL-02](reports/mysql-02.md) | A leading constant sort key changes the order of values in `GROUP_CONCAT`. |
| MySQL | Logic | confirmed | [MySQL-03](reports/mysql-03.md) | `UNION` truncates strings that grow during `REPLACE`. |
| MySQL | Logic | confirmed | [MySQL-04](reports/mysql-04.md) | Equivalent numeric patterns match different rows under the `utf16_unicode_ci` collation. |
| MySQL | Logic | confirmed | [MySQL-05](reports/mysql-05.md) | With a binary connection character set, wrapping a filter in `CASE` admits an extra row. |
| MySQL | Logic | confirmed | [MySQL-06](reports/mysql-06.md) | Identical `UNION` branches return different counts for the same `EXCEPT ALL` result. |
| MySQL | Logic | confirmed | [MySQL-07](reports/mysql-07.md) | An index skip scan drops matching rows from a `DISTINCT` query with an explicit collation. |
| MySQL | Logic | confirmed | [MySQL-08](reports/mysql-08.md) | An unsigned integer incorrectly matches a computed negative value in an `IN` list. |
| MySQL | Logic | confirmed | [MySQL-09](reports/mysql-09.md) | `UNION` drops a stored date with a zero component after the SQL mode changes. |
| MySQL | Logic | confirmed | [MySQL-10](reports/mysql-10.md) | An `ALL` comparison over an empty subquery drops rows when the optimizer rewrites the subquery. |
| MySQL | Logic | confirmed | [MySQL-11](reports/mysql-11.md) | Buffering the result of a query with an `IN` filter admits an extra row. |
| MySQL | Logic | confirmed | [MySQL-12](reports/mysql-12.md) | A `ROLLUP` query with a window function loses rows when `SUM` is wrapped in `CASE`. |
| MySQL | Logic | confirmed | [MySQL-13](reports/mysql-13.md) | Applying `IS TRUE` to an `IN` predicate returns `NULL` instead of false. |
| MySQL | Logic | confirmed | [MySQL-14](reports/mysql-14.md) | Wrapping a scalar count in a `CASE` with identical branches changes which rows pass a filter. |
| MySQL | Logic | confirmed | [MySQL-15](reports/mysql-15.md) | A row membership test returns `NULL` instead of false when a candidate contains a scalar subquery. |
| MySQL | Logic | confirmed | [MySQL-16](reports/mysql-16.md) | On empty input, a correlated count returns zero in one form and `NULL` in an equivalent form. |
| MySQL | Logic | confirmed | [MySQL-17](reports/mysql-17.md) | Reading a grouped result through a CTE drops a rollup row. |
| MySQL | Logic | confirmed | [MySQL-18](reports/mysql-18.md) | Equivalent date-time range predicates select different numbers of rows. |
| MariaDB | Logic | confirmed | [MariaDB-01](reports/mariadb-01.md) | An indexed `DISTINCT` query with `LIKE` drops a match when values differ only in trailing spaces. |
| MariaDB | Logic | confirmed | [MariaDB-02](reports/mariadb-02.md) | `UNION` turns a `NULL` encryption result into an empty binary string. |
| MariaDB | Logic | confirmed | [MariaDB-03](reports/mariadb-03.md) | `UNION` loses a stored date with a zero component after stricter date checks are enabled. |
| MariaDB | Logic | confirmed | [MariaDB-04](reports/mariadb-04.md) | A self-join counts two distinct values where only one exists. |
| MariaDB | Logic | confirmed | [MariaDB-05](reports/mariadb-05.md) | A nested aggregate over empty input turns a true predicate into `NULL`. |
| MariaDB | Logic | confirmed | [MariaDB-06](reports/mariadb-06.md) | An equivalent metadata filter drops a matching row from `INFORMATION_SCHEMA.COLUMNS`. |
| MariaDB | Logic | confirmed | [MariaDB-07](reports/mariadb-07.md) | A grouped `DISTINCT` query merges different groups when standard deviation is wrapped in `CASE`. |
| MariaDB | Logic | confirmed | [MariaDB-08](reports/mariadb-08.md) | `UNION` appends zero bytes to a time value under the binary character set. |
| MariaDB | Logic | pending | [MariaDB-09](reports/mariadb-09.md) | An indexed query misses a row after a change to an unrelated in-memory table. |
| SQLite | Error | pending | [SQLite-01](reports/sqlite-01.md) | A compound query accepts a very large `ORDER BY` column position outside its result columns. |
| SQLite | Error | pending | [SQLite-02](reports/sqlite-02.md) | A correlated reference in `LIMIT` raises a missing-column error. |
| SQLite | Error | fixed | [SQLite-03](reports/sqlite-03.md) | SQLite rejects a correlated aggregate in a compound query as a misuse of `SUM`. |
| SQLite | Logic | fixed | [SQLite-04](reports/sqlite-04.md) | Comparing a row ID with a floating-point boundary drops a row in one of two equivalent queries. |
| SQLite | Logic | fixed | [SQLite-05](reports/sqlite-05.md) | A row-value comparison ignores the explicit collation of a value supplied by a subquery. |
| SQLite | Logic | fixed | [SQLite-06](reports/sqlite-06.md) | `EXCEPT` uses the sort collation to compare set members when a CTE is materialized. |
| TiDB | Logic | fixed | [TiDB-01](reports/tidb-01.md) | An unsigned integer expression produces zero in one branch of a `UNION`. |
| TiDB | Logic | confirmed | [TiDB-02](reports/tidb-02.md) | `CASE` widens a bit value and adds a leading zero byte. |
| TiDB | Error | confirmed | [TiDB-03](reports/tidb-03.md) | Measuring the length of a bit-valued `CASE` expression raises an internal error. |
| TiDB | Logic | confirmed | [TiDB-04](reports/tidb-04.md) | The Cascades planner returns no rows for a populated table with a clustered character key. |
| TiDB | Logic | fixed | [TiDB-05](reports/tidb-05.md) | `UNION` truncates a formatted UUID from 36 to 33 characters. |
| TiDB | Error | confirmed | [TiDB-06](reports/tidb-06.md) | The Cascades planner cannot produce a plan when a query references the same CTE twice. |
| TiDB | Logic | fixed | [TiDB-07](reports/tidb-07.md) | `DISTINCT` merges rollup rows that have different `GROUPING` values. |
| TiDB | Logic | fixed | [TiDB-08](reports/tidb-08.md) | A CTE drops the aggregate row for empty input when a subquery references an outer `SUM`. |
| TiDB | Logic | confirmed | [TiDB-09](reports/tidb-09.md) | `UNION` retains duplicate decimal quotients computed from a constant and a column. |
| DuckDB | Logic | fixed | [DuckDB-01](reports/duckdb-01.md) | A correlated membership test with a right join returns `NULL` instead of false. |
| DuckDB | Logic | fixed | [DuckDB-02](reports/duckdb-02.md) | A continuous quantile ignores descending order when its sort keys include a constant. |
| DuckDB | Error | pending | [DuckDB-03](reports/duckdb-03.md) | Equivalent membership predicates disagree on whether a conversion fails. |
| DuckDB | Logic | fixed | [DuckDB-04](reports/duckdb-04.md) | A recursive CTE terminates early when it counts rows from a serialized query. |
| DuckDB | Error | fixed | [DuckDB-05](reports/duckdb-05.md) | A `BITSTRING_AGG` subquery used as a range bound fails while retrieving statistics. |
| DuckDB | Error | pending | [DuckDB-06](reports/duckdb-06.md) | Equivalent scalar bounds disagree on whether an integer overflow is reported. |
| DuckDB | Error | fixed | [DuckDB-07](reports/duckdb-07.md) | An incorrect narrowing cast causes a sum of distinct values to fail. |
| DuckDB | Logic | fixed | [DuckDB-08](reports/duckdb-08.md) | `DISTINCT` drops rows that differ in fields expanded from a struct. |
| DuckDB | Logic | fixed | [DuckDB-09](reports/duckdb-09.md) | An outer count returns zero for a correlated aggregate that produces one row over empty input. |
| DuckDB | Error | fixed | [DuckDB-10](reports/duckdb-10.md) | DuckDB tries to convert a Boolean value to the `NULL` type in a nonrecursive `UNION ALL` inside `WITH RECURSIVE`. |
| DuckDB | Logic | fixed | [DuckDB-11](reports/duckdb-11.md) | Converting a struct to a union value yields different results across recursive iterations. |
| DuckDB | Error | fixed | [DuckDB-12](reports/duckdb-12.md) | A correlated `IN` subquery under a left join fails with an internal column-binding error. |
| DuckDB | Error | fixed | [DuckDB-13](reports/duckdb-13.md) | Join reordering leaves a filter referring to a column that is no longer bound. |
| DuckDB | Logic | fixed | [DuckDB-14](reports/duckdb-14.md) | A correlated `HAVING` query returns `NULL` for a projected constant. |
| DuckDB | Error | fixed | [DuckDB-15](reports/duckdb-15.md) | Converting a correlated list to an array raises an internal error. |
| DuckDB | Error | fixed | [DuckDB-16](reports/duckdb-16.md) | A cast on a struct field fails on a row that the query should have filtered out. |
