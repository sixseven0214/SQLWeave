# A valid aggregate result is narrowed to an eight-bit value

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

Wrapping a WHERE predicate in a CASE expression with identical branches causes `SELECT DISTINCT sum(j)` to fail with a conversion error.

The sum is valid, but the optimized plan introduces a narrowing cast after the aggregate. In the reduced example, the result `400` is cast to `UTINYINT`, causing an exception.

### To Reproduce

```sql
CREATE TABLE t(j INTEGER);
INSERT INTO t VALUES (200), (200);

-- Works: returns 400.
SELECT DISTINCT sum(j)
FROM t
WHERE j IS NOT NULL;

-- Fails.
SELECT DISTINCT sum(j)
FROM t
WHERE CASE WHEN (SELECT count(*) FROM range(1)) = 1
    THEN j IS NOT NULL
    ELSE j IS NOT NULL
END;
```

Actual error:

```text
Conversion Error: Type INT128 with value 400 can't be cast because the value is out of range for the destination type UINT8
```

Expected result:

```text
400
```

Both CASE branches contain the original predicate, so the wrapper should not change the result.

Additional observations:

- Removing `DISTINCT` from the failing query makes it return `400`.
- In the original reproduction, both `PRAGMA disable_optimizer` and disabling only `compressed_materialization` avoid the error.
- The original failing plan contains `CAST(... AS UTINYINT)` immediately after the aggregate and before the grouping operation implementing DISTINCT. The corresponding SUM result is `7500`.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
