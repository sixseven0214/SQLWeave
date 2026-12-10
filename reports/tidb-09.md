# A union retains two equal decimal quotients

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** confirmed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings:

```sql
CREATE TABLE t (a INT);
INSERT INTO t VALUES (1);

SELECT 1 / 5 AS x
UNION
SELECT a / 5 FROM t;
```

Equality control:

```sql
SELECT 1 / 5 AS lhs,
       a / 5 AS rhs,
       (1 / 5) = (a / 5) AS equal_value
FROM t;
```

### 2. What did you expect to see? (Required)

The UNION query should return exactly one row:

```text
+--------+
| x      |
+--------+
| 0.2000 |
+--------+
```

Both branches evaluate to the same exact DECIMAL value, 0.2. UNION uses distinct semantics and should remove the duplicate row.

### 3. What did you see instead (Required)

The UNION query returns two identical rows:

```text
+--------+
| x      |
+--------+
| 0.2000 |
| 0.2000 |
+--------+
```

The equality control recognizes the two values as equal:

```text
+--------+--------+-------------+
| lhs    | rhs    | equal_value |
+--------+--------+-------------+
| 0.2000 | 0.2000 |           1 |
+--------+--------+-------------+
```

Explicitly casting both results to the same DECIMAL type returns the expected single row:

```sql
SELECT CAST(1 / 5 AS DECIMAL(10,4)) AS x
UNION
SELECT CAST(a / 5 AS DECIMAL(10,4)) FROM t;
```

Additional observations:

- Reproduced using the native mysql client, independently of the test harness.
- The minimal query returned two rows in three consecutive executions.
- Reproduced with `tidb_enable_cascades_planner = OFF` and the default `div_precision_increment = 4`.
- Setting `tidb_enable_vectorized_expression = OFF` does not eliminate the issue.
- `SELECT 1 / 5 UNION SELECT 1 / 5` correctly returns one row.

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
