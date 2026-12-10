# Duplicate elimination overlooks an expanded result column

**Database:** DuckDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### What happens?

Combining struct and list UNNEST in a SELECT DISTINCT query incorrectly collapses three distinct rows into one.

The struct expands into two columns, and the list produces a third column with different values. However, the DISTINCT plan groups by only the first two columns and applies first() to the third column.

The issue persists with the optimizer disabled.

### To Reproduce

No tables or external data are required.

```sql
SELECT DISTINCT
    unnest({'a': 44, 'b': 88}),
    unnest([1, 2, 3]);
```

Actual result:

```text
44  88  1
```

Expected result, ignoring row order:

```text
44  88  1
44  88  2
44  88  3
```

The three rows differ in their third column and should all survive DISTINCT.

Moving DISTINCT into an outer query produces the expected three rows:

```sql
SELECT DISTINCT *
FROM (
    SELECT
        unnest({'a': 44, 'b': 88}),
        unnest([1, 2, 3])
) AS q;
```

Intersecting the original query without DISTINCT with itself also returns all three rows:

```sql
SELECT unnest({'a': 44, 'b': 88}), unnest([1, 2, 3])
INTERSECT
SELECT unnest({'a': 44, 'b': 88}), unnest([1, 2, 3]);
```

EXPLAIN for the failing query contains:

```text
Hash Group By
  Groups: #0, #1
  Aggregates: first(#2)
```

The output has three columns, but the grouping keys omit the third column.

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.0.0

### DuckDB Client:

Python 3.12.4, DuckDB Python package
