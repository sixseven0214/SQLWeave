# A filter retains an outdated projection after join reordering

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

Adding an always-false disjunct to a WHERE clause causes a LEFT JOIN query containing IN and ANY subqueries to fail with an internal column-binding error.

The query should return 3. Disabling only the join_order optimizer restores the expected result.


### To Reproduce

Run the following SQL in a fresh database:

```sql
CREATE TABLE t(i INTEGER, b BOOLEAN);
INSERT INTO t VALUES
    (1, TRUE),
    (2, FALSE),
    (NULL, NULL);

CREATE TABLE s(i INTEGER);
INSERT INTO s VALUES (1), (3);

WITH c AS (
    SELECT a.i,
           b.i <> ANY (SELECT i FROM s)
    FROM t AS a
    LEFT JOIN t AS b
      ON a.b = b.b
     AND b.i IN (SELECT i FROM s)
    WHERE (SELECT COUNT(*) FROM (VALUES (1), (2), (3))) = 3
       OR (a.i IS NULL AND a.i IS NOT NULL)
)
SELECT (SELECT COUNT(*) FROM c);
```

Actual error:

```text
INTERNAL Error: Failed to bind column reference "i" [9.1] (bindings: {#[8.0], #[8.1], #[31.0], #[9.0], #[52.0]})
```

Expected result:

```text
3
```

The scalar count is 3, and the added expression:

```sql
a.i IS NULL AND a.i IS NOT NULL
```

is false for every row. Therefore, the WHERE condition is always true.

Removing the added OR condition makes the query succeed and return 3.

The failing query also succeeds after executing:

```sql
SET disabled_optimizers = 'join_order';
```

Disabling only filter_pushdown or outer_join_simplification does not avoid the internal error.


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
