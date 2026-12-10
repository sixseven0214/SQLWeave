# Correlation loses the row produced by an aggregate on empty input

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

Adding an always-true correlated predicate changes the result of `COUNT(*)` over `SELECT DISTINCT MIN(a)` from `1` to `0`.

The inner table is empty. An aggregate without GROUP BY should still produce one row containing NULL, and DISTINCT should preserve that row. Therefore, both queries below should return `(3, 1)`.

### To Reproduce

Run the following SQL in a fresh database:

```sql
CREATE TABLE t(m INTEGER);
INSERT INTO t VALUES (3);
CREATE TABLE e(a INTEGER);

-- Returns (3, 1), as expected.
SELECT m,
       (SELECT COUNT(*)
        FROM (
            SELECT DISTINCT MIN(a)
            FROM e
        )) AS n
FROM t;

-- Returns (3, 0), expected (3, 1).
SELECT m,
       (SELECT COUNT(*)
        FROM (
            SELECT DISTINCT MIN(a)
            FROM e
            WHERE t.m IS NULL OR t.m IS NOT NULL
        )) AS n
FROM t;
```

Actual results, respectively:

```text
m  n
3  1

m  n
3  0
```

Expected result for both queries:

```text
m  n
3  1
```

The added predicate is true for every outer row, including when `m` is NULL, so it should not change the result.

Removing DISTINCT from the second query restores the expected result:

```sql
SELECT m,
       (SELECT COUNT(*)
        FROM (
            SELECT MIN(a)
            FROM e
            WHERE t.m IS NULL OR t.m IS NOT NULL
        )) AS n
FROM t;
```

Result:

```text
m  n
3  1
```

The incorrect result also occurs when executing `PRAGMA disable_optimizer` before running the reproduction queries.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962

### DuckDB Client:

Python 3.12.7, DuckDB Python package
