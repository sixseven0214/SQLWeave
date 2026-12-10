# A conversion changes its own input between recursive iterations

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

A scalar subquery over constant STRUCT values produces different results across recursive iterations.

Both input rows below should TRY_CAST to NULL: the first has an invalid union tag, and the second has a non-NULL inactive member. Therefore, SELECT DISTINCT should produce one row, and COUNT(*) should remain 1.

Instead, the count changes from 1 to 2 in the second recursive iteration.

Disabling the optimizer restores the expected result.

### To Reproduce

No tables or external data are required.

```sql
WITH RECURSIVE r(iter, n) AS (
    SELECT 0, 0

    UNION ALL

    SELECT iter + 1,
           CAST((
               SELECT COUNT(*)
               FROM (
                   SELECT DISTINCT
                          TRY_CAST(s AS UNION(a INTEGER, b VARCHAR))
                   FROM (VALUES
                       ({'tag': 7::UTINYINT,
                         'a': '2',
                         'b': NULL::VARCHAR}),
                       ({'tag': 0::UTINYINT,
                         'a': '3',
                         'b': 'y'})
                   ) AS v(s)
               )
           ) AS INTEGER)
    FROM r
    WHERE iter < 2
)
SELECT * FROM r ORDER BY iter;
```

Actual result:

```text
iter  n
0     0
1     1
2     2
```

Expected result:

```text
iter  n
0     0
1     1
2     1
```

The input values do not depend on the recursive CTE and remain unchanged between iterations.

Executing the following before rerunning the query produces the expected result:

```sql
PRAGMA disable_optimizer;
```

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962

### DuckDB Client:

Python 3.12.7, DuckDB Python package
