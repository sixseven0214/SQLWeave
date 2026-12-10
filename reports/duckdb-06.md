# Two forms of a bound disagree on integer overflow

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** pending

## Report content

### What happens?

Replacing a literal with a scalar subquery returning the same INTEGER value changes a query from succeeding to raising an integer-overflow exception.

The overflowing multiplication is present in both queries. The difference appears related to predicate evaluation order or optimization.

### To Reproduce

```sql
CREATE TABLE t(x INTEGER);
INSERT INTO t VALUES (50000);

-- Query 1: succeeds.
SELECT count(*)
FROM t
WHERE x * x * (SELECT x FROM t) IS NOT NULL
  AND x NOT BETWEEN -50000 AND NULL;
```

Result:

```text
0
```

Replace the lower bound with a scalar subquery returning the same value:

```sql
-- Query 2: fails.
SELECT count(*)
FROM t
WHERE x * x * (SELECT x FROM t) IS NOT NULL
  AND x NOT BETWEEN -(SELECT x FROM t) AND NULL;
```

Error:

```text
Out of Range Error: Overflow in multiplication of INT32 (50000 * 50000)!
```

Both lower bounds evaluate to `-50000`. The multiplication `x * x` overflows INT32 in either query if evaluated.

Additional observations:

- With `PRAGMA disable_optimizer`, both queries raise the overflow exception.
- Replacing `x * x` with `CAST(x AS BIGINT) * x` makes both queries succeed and return `0`.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
