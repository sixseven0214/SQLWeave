# An inlined CTE loses the aggregate row for empty input

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings. The table intentionally contains no rows.

```sql
CREATE TABLE t (a INT);

-- Direct query.
SELECT (SELECT 1 WHERE SUM(t.a)) AS x FROM t;

-- The same query body wrapped in a CTE.
WITH c AS (
    SELECT (SELECT 1 WHERE SUM(t.a)) AS x FROM t
)
SELECT * FROM c;

-- Count the CTE's rows.
WITH c AS (
    SELECT (SELECT 1 WHERE SUM(t.a)) AS x FROM t
)
SELECT COUNT(*) FROM c;

-- Derived-table control using the same query body.
SELECT COUNT(*)
FROM (
    SELECT (SELECT 1 WHERE SUM(t.a)) AS x FROM t
) AS d;
```

### 2. What did you expect to see? (Required)

The direct query and `SELECT * FROM c` should both return one row containing NULL. Wrapping the same query body in a CTE should preserve its result.

Both COUNT(*) queries should return `1`. A NULL-valued result row must still be counted by COUNT(*).

The SUM references only the outer query's column. The direct query's plan includes an outer aggregation, which produces a result row even when the input table is empty.

### 3. What did you see instead (Required)

```text
Query                                     Actual result
Direct query                              One row: NULL
WITH c AS (...) SELECT * FROM c           Empty set
WITH c AS (...) SELECT COUNT(*) FROM c    0
SELECT COUNT(*) FROM (...) AS d           1
```

The CTE changes the result cardinality, while the equivalent derived-table wrapper preserves the expected single row.

The EXPLAIN plans also differ:

- The direct query contains a HashAgg computing the outer SUM, followed by an Apply.
- The CTE `SELECT *` plan no longer contains that SUM aggregation and reads the empty table through a join plan.
- The CTE COUNT(*) plan counts rows from the empty base table and returns `0`.

Additional observations:

- An ordinary `SELECT SUM(a) FROM t` and its CTE wrapper both correctly return one NULL-valued row.
- The following alternative form also changes from one NULL-valued row to an empty result when wrapped in a CTE:

  ```sql
  CREATE TABLE t2 (b INT);

  SELECT (SELECT SUM(t.a) FROM t2) AS x FROM t;

  WITH c AS (
      SELECT (SELECT SUM(t.a) FROM t2) AS x FROM t
  )
  SELECT * FROM c;
  ```


### 4. What is your TiDB version? (Required)

Output of `SELECT tidb_version()`:

```text
Release Version: v8.5.8
Edition: Community
Git Branch: HEAD
UTC Build Time: 2026-08-27 07:20:33
GoVersion: go1.25.12
Race Enabled: false
Check Table Before Drop: false
Store: unistore
```
