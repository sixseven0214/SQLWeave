# A date conversion reaches a discarded struct value

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

Wrapping a filter in an equivalent CASE expression causes a date conversion error for a row that should be filtered out.

The input contains one valid date string and one empty string. The filter excludes the empty string, and the baseline query returns the valid date. The equivalent CASE-wrapped filter instead causes the SELECT expression to attempt to cast the empty string.

The issue disappears with `PRAGMA disable_optimizer`. Disabling either `unused_columns` or `cte_inlining` individually also avoids the error.

### To Reproduce

Run in a fresh database:

```sql
CREATE TABLE dates(s VARCHAR);
INSERT INTO dates VALUES ('2023-01-01'), ('');

-- Baseline:
WITH extracted AS (
    SELECT {'d': s} AS g FROM dates
)
SELECT g.d::DATE
FROM extracted
WHERE length(g.d) > 0;

-- Equivalent filter:
WITH extracted AS (
    SELECT {'d': s} AS g FROM dates
)
SELECT g.d::DATE
FROM extracted
WHERE CASE WHEN (SELECT 1) = 1
           THEN length(g.d) > 0 OR (SELECT 1) <> 1
           ELSE length(g.d) > 0 OR (SELECT 1) <> 1
      END;
```

Expected result for both queries:

```text
2023-01-01
```

The baseline returns the expected result. The second query fails:

```text
Conversion Error: invalid date field format: "", expected format is (YYYY-MM-DD)
```

Each `(SELECT 1)` returns `1`, and both CASE branches are identical. Therefore, the second filter is equivalent to `length(g.d) > 0`.

In fresh connections, each of the following settings independently makes the failing query return the expected date:

```sql
PRAGMA disable_optimizer;
```

```sql
SET disabled_optimizers = 'unused_columns';
```

```sql
SET disabled_optimizers = 'cte_inlining';
```

Replacing the CTE with a derived table also avoids the error.

The failing query's EXPLAIN plan places the CAST projection below the Blockwise NL Join that evaluates the filter, consistent with the conversion being evaluated before the empty-string row is removed.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962

### DuckDB Client:

Python 3.12.7, locally built DuckDB Python package
