# A recursive count stops before reaching the final depth

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

A recursive CTE stops before producing all expected rows when its termination condition uses a scalar subquery over `json_execute_serialized_sql`.

The subquery counts two rows, so the recursion should produce depths `0`, `1`, and `2`. However, only `0` and `1` are returned.

Materializing the input CTE or disabling the optimizer restores the expected result.

### To Reproduce

No tables or external data are required.

```sql
WITH RECURSIVE
c AS (
    SELECT * FROM json_execute_serialized_sql(
        json_serialize_sql('SELECT 1 UNION ALL SELECT 2')
    )
),
walk(depth) AS (
    SELECT 0
    UNION ALL
    SELECT depth + 1
    FROM walk
    WHERE depth < (SELECT count(*) FROM c)
)
SELECT depth FROM walk ORDER BY depth;
```

Actual result:

```text
0
1
```

Expected result:

```text
0
1
2
```

The CTE `c` contains two rows, so the recursive condition should remain `depth < 2`.

Both of the following independently produce the expected result:

- Change `c AS (` to `c AS MATERIALIZED (`.
- Execute `PRAGMA disable_optimizer` before running the original query.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
