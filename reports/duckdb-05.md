# A range bound loses the statistics used by a window aggregate

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

A scalar subquery containing `BITSTRING_AGG(id) OVER ()` executes successfully on its own, but fails when used as the argument to `range()`.

The failure is a statistics-related `BinderException`. Supplying explicit min/max bounds to `BITSTRING_AGG` avoids the error.

### To Reproduce

```sql
CREATE TABLE bt(id INTEGER);
INSERT INTO bt VALUES (1), (2), (3);

-- Works: returns 3.
SELECT count(*)
FROM (
    SELECT DISTINCT id, bitstring_agg(id) OVER () AS w
    FROM bt
);

-- Fails when the same subquery is used as a RANGE argument.
SELECT *
FROM range((
    SELECT count(*)
    FROM (
        SELECT DISTINCT id, bitstring_agg(id) OVER () AS w
        FROM bt
    )
));
```

Actual error:

```text
Binder Error: Could not retrieve required statistics. Alternatively, try by providing the statistics explicitly: BITSTRING_AGG(col, min, max)
```

Expected result:

```text
0
1
2
```

The scalar subquery returns `3` independently, so using it as the argument to `range()` should produce the same result as `range(3)`.

Providing explicit bounds makes the query succeed:

```sql
SELECT *
FROM range((
    SELECT count(*)
    FROM (
        SELECT DISTINCT id, bitstring_agg(id, 1, 3) OVER () AS w
        FROM bt
    )
));
```

Result:

```text
0
1
2
```

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
