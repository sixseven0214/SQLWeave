# Cascades cannot plan multiple references to one CTE

**Database:** TiDB · **Type:** Error · **Status (November 2026):** confirmed

## Report content

### 1. Minimal reproduce step (Required)

No tables or data are required. Run the following statements with default session settings apart from explicitly enabling Cascades:

```sql
SET tidb_enable_cascades_planner = ON;

WITH c AS (SELECT 1 AS a)
SELECT * FROM c
UNION
SELECT * FROM c;
```

The issue reproduces using the native `mysql` client, independently of the test harness.

### 2. What did you expect to see? (Required)

The query should execute successfully and return one row:

```text
a
1
```

### 3. What did you see instead (Required)

```text
ERROR 1815 (HY000): Internal : Can't find a proper physical plan for this query
```

Disabling Cascades makes the same query succeed:

```sql
SET tidb_enable_cascades_planner = OFF;

WITH c AS (SELECT 1 AS a)
SELECT * FROM c
UNION
SELECT * FROM c;
-- Returns one row: 1.
```

The following controls succeed with Cascades enabled:

```sql
SET tidb_enable_cascades_planner = ON;

-- UNION without a CTE.
SELECT 1 AS a UNION SELECT 1 AS a;

-- A single reference to the CTE.
WITH c AS (SELECT 1 AS a)
SELECT * FROM c;

-- UNION with only one reference to the CTE.
WITH c AS (SELECT 1 AS a)
SELECT * FROM c UNION SELECT 2;

-- Two separately defined CTEs, each referenced once.
WITH c1 AS (SELECT 1 AS a), c2 AS (SELECT 1 AS a)
SELECT * FROM c1 UNION SELECT * FROM c2;
```

However, referencing the same CTE twice also produces error 1815 with UNION ALL and a self-join:

```sql
WITH c AS (SELECT 1 AS a)
SELECT * FROM c UNION ALL SELECT * FROM c;

WITH c AS (SELECT 1 AS a)
SELECT x.a, y.a FROM c AS x JOIN c AS y;
```


### 4. What is your TiDB version? (Required)

Output of `SELECT tidb_version()`:

```text
Release Version: v8.5.8
Edition: Community
Git Branch: HEAD
UTC Build Time: 2026-08-27 07:20:33
GoVersion: go1.25.12
Race Enabled: false
Check Table Before Drop: false
Store: unistore
```
