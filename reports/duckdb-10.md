# A nonrecursive union of null and true loses its Boolean type

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

A non-recursive CTE containing `SELECT NULL UNION ALL SELECT TRUE` works with `WITH`, but fails with `WITH RECURSIVE`:

```text
Conversion Error: Unimplemented type for cast (BOOLEAN -> "NULL")
```

The CTE does not reference itself. Its UNION ALL should resolve the output column to BOOLEAN and return NULL and TRUE. Adding RECURSIVE should not cause TRUE to be cast to the internal NULL type.

### To Reproduce

No tables or external data are required.

```sql
-- Works: returns NULL and TRUE.
WITH c AS (
    SELECT NULL
    UNION ALL
    SELECT TRUE
)
SELECT * FROM c;

-- Fails.
WITH RECURSIVE c AS (
    SELECT NULL
    UNION ALL
    SELECT TRUE
)
SELECT * FROM c;
```

Actual result for the second query:

```text
Conversion Error: Unimplemented type for cast (BOOLEAN -> "NULL")
```

Expected result, matching the first query:

```text
NULL
true
```

Explicitly typing the initial NULL avoids the error:

```sql
WITH RECURSIVE c AS (
    SELECT NULL::BOOLEAN
    UNION ALL
    SELECT TRUE
)
SELECT * FROM c;
```

This correctly returns NULL and TRUE.

Additional observations:

- Reversing the branches to `SELECT TRUE UNION ALL SELECT NULL` also succeeds.
- Adding `AS MATERIALIZED` does not avoid the error.
- The error still occurs with `PRAGMA disable_optimizer`.
- The failing CTE does not perform any recursion.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962

### DuckDB Client:

Python 3.12.7, DuckDB Python package
