# Equivalent membership filters disagree on a conversion error

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** pending

## Report content

### What happens?

An `IN` predicate succeeds when used directly in `WHERE`, but raises a conversion error when wrapped in a `CASE` expression whose two branches contain the same predicate.

The input table contains only integers `1` and `2`. The predicate is `i IN ('1', '2', 'y')`.

I understand that `'y'` cannot be converted to INTEGER and that evaluation strategies can affect whether this error is encountered. I would like to clarify whether the difference below is intended behavior.

### To Reproduce

Run the following SQL in a fresh database:

```sql
CREATE TABLE t(i INTEGER);
INSERT INTO t VALUES (1), (2);

SELECT * FROM t
WHERE i IN ('1', '2', 'y');
```

This succeeds and returns both rows:

```text
1
2
```

Now wrap the predicate in a CASE expression with identical branches:

```sql
SELECT * FROM t
WHERE CASE WHEN (SELECT 1) = 1
    THEN i IN ('1', '2', 'y')
    ELSE i IN ('1', '2', 'y')
END;
```

This fails:

```text
Conversion Error: Could not convert string 'y' to INT32
```

Both CASE branches contain the original predicate, and the condition evaluates to true.

Additional observations:

- With `PRAGMA disable_optimizer`, both queries raise the conversion error.
- Replacing `'y'` with `'3'` makes both queries succeed and return the same rows.
- The optimized plan for the direct WHERE predicate contains:

```sql
(i = 1) OR (i = 2) OR (i = CAST('y' AS INTEGER))
```

- The CASE query retains the IN expressions inside the CASE condition in its execution plan.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
