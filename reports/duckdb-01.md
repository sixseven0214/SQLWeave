# An empty membership group inherits a null result

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

A correlated `IN` subquery incorrectly returns `NULL` instead of `FALSE` for a `NULL` outer value when its RHS contains a `RIGHT JOIN` and `range()` with a scalar aggregate subquery as its argument.

The argument evaluates to `1`. Replacing it with the literal `1` produces the expected result.

### To Reproduce

Run the following SQL in a fresh database:

```sql
CREATE TABLE t(i INTEGER);
INSERT INTO t VALUES (1), (NULL);

SELECT i, i IN (
    SELECT r.i
    FROM range((SELECT count(*) + (SELECT 0) FROM (SELECT 1)))
    RIGHT JOIN (
        SELECT * FROM t AS r WHERE r.i = t.i
    ) AS r ON true
) AS result
FROM t
ORDER BY i NULLS LAST;
```

Actual result:

```text
i     result
1     true
NULL  NULL
```

Expected result:

```text
i     result
1     true
NULL  false
```

For the outer row where `i IS NULL`, the predicate `r.i = t.i` cannot evaluate to true. The right-hand input of the `RIGHT JOIN` is therefore empty, and the join returns no rows. Consequently, `NULL IN (empty subquery)` should evaluate to `FALSE`.

Replacing the `range()` argument with its evaluated value produces the expected result:

```sql
SELECT i, i IN (
    SELECT r.i
    FROM range(1)
    RIGHT JOIN (
        SELECT * FROM t AS r WHERE r.i = t.i
    ) AS r ON true
) AS result
FROM t
ORDER BY i NULLS LAST;
```

Result:

```text
i     result
1     true
NULL  false
```

The incorrect result also occurs with `PRAGMA disable_optimizer`.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package

### Hardware:

Not applicable; this is a correctness issue.
