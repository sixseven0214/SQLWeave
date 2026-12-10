# A correlated membership expression loses a column during binding

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

A LEFT JOIN containing an IN subquery with a correlated CASE expression fails with an internal column-binding error.

Both CASE branches return the same input column, so the expression should preserve the IN subquery's values.

The query should return one row containing 42, but instead raises:

```text
INTERNAL Error: Failed to bind column reference "x"
```

The error also occurs with the optimizer disabled.

### To Reproduce

Run the following SQL in a fresh database:

```sql
CREATE TABLE t(i INTEGER);
INSERT INTO t VALUES (1), (2), (NULL);

CREATE TABLE s(i INTEGER);
INSERT INTO s VALUES (1), (3);

CREATE VIEW v AS SELECT 42 AS x;

SELECT *
FROM v
WHERE (
    SELECT COUNT(*)
    FROM (
        SELECT a.i,
               b.i <> ANY (SELECT i FROM s)
        FROM t AS a
        LEFT JOIN t AS b ON b.i IN (
            SELECT CASE
                WHEN v.x IS NULL OR NOT v.x IS NULL
                THEN i ELSE i
            END AS i
            FROM s
        )
    ) AS q
) = 3;
```

Actual error:

```text
INTERNAL Error: Failed to bind column reference "x" [43.0] (bindings: {#[58.0], #[35.0]})
```

Expected result:

```text
x
42
```

The IN subquery should return 1 and 3. Only the row where `b.i = 1` matches, so the LEFT JOIN produces one row for each of the three rows in `a`. Consequently, COUNT(*) should be 3 and the outer row should be retained.

Executing `PRAGMA disable_optimizer` before the SELECT does not avoid the internal error.


### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962-gc011f472385e, commit c011f472385e3a3f00ad07aa3d00bcd51e4e923f

### DuckDB Client:

Python 3.12.7, DuckDB Python package

### Hardware:

_No response_

### Did you include all relevant configuration (e.g., CPU architecture, Linux distribution) to reproduce the issue?

- [x] Yes, I have

### Did you include all code required to reproduce the issue?

- [x] Yes, I have

### Did you include all relevant data sets for reproducing the issue?

Yes
