# A constant sort key reverses the endpoint of a quantile

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

Adding a constant sorting expression to `quantile_cont` changes the result, even though the effective ordering remains unchanged.

With `ORDER BY x DESC`, the zeroth quantile of values `(1, 2)` is correctly returned as `2.0`. Adding a constant sorting expression causes the result to become `1.0`, as if ascending order were used.

### To Reproduce

No tables or external data are required.

```sql
SELECT quantile_cont(x, 0.0 ORDER BY x DESC)
FROM (VALUES (1), (2)) AS t(x);

SELECT quantile_cont(x, 0.0 ORDER BY (SELECT 1) = 1, x DESC)
FROM (VALUES (1), (2)) AS t(x);
```

Actual results, respectively:

```text
2.0
1.0
```

Expected results:

```text
2.0
2.0
```

The added expression `(SELECT 1) = 1` is true for every input row, so the effective ordering should remain `x DESC`.

The issue also occurs when the constant expression follows `x DESC`:

```sql
SELECT quantile_cont(x, 0.0 ORDER BY x DESC, (SELECT 1))
FROM (VALUES (1), (2)) AS t(x);
```

Actual result:

```text
1.0
```

Expected result:

```text
2.0
```

Executing `PRAGMA disable_optimizer` before these queries does not change the behavior.

In the tested version, `bind_aggregate_expression.cpp` only applies the descending-quantile handling when `aggr.OrderBy()->orders.size() == 1`. Adding another sorting expression bypasses that handling, which appears to explain the result.

If multiple sorting expressions are unsupported for this function, a binding error would be preferable to silently ignoring the descending direction.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package

### Hardware:

Not applicable; this is a correctness issue.
