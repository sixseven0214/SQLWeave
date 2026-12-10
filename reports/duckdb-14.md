# An empty aggregate group loses its constant projection

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

Replacing a constant projection with an equivalent scalar subquery changes the result of a correlated aggregate subquery.

For an empty input, `HAVING SUM(i) IS NULL` is true. Projecting `7` correctly returns `7`, but projecting `(SELECT 7)` incorrectly returns `NULL`.

The issue also reproduces with `PRAGMA disable_optimizer`.

### To Reproduce

Run in a fresh database:

```sql
CREATE TABLE o(i INTEGER);
INSERT INTO o VALUES (1), (2);

CREATE TABLE inn(i INTEGER);
INSERT INTO inn VALUES (1);

-- Baseline:
SELECT o.i,
       (SELECT 7
        FROM inn
        WHERE inn.i = o.i
        HAVING SUM(inn.i) IS NULL) AS v
FROM o
ORDER BY o.i;

-- Replace 7 with an equivalent scalar subquery:
SELECT o.i,
       (SELECT (SELECT 7)
        FROM inn
        WHERE inn.i = o.i
        HAVING SUM(inn.i) IS NULL) AS v
FROM o
ORDER BY o.i;
```

Baseline result, also expected for the second query:

```text
i  v
1  NULL
2  7
```

Actual result of the second query:

```text
i  v
1  NULL
2  NULL
```

For `o.i = 2`, the inner input is empty, so `SUM(inn.i)` is NULL and the HAVING condition passes. Both projection expressions evaluate to `7`, so both queries should return `7` for that outer row.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962

### DuckDB Client:

Python 3.12.7, locally built DuckDB Python package
