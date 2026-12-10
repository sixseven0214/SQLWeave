# Combining two unsigned aggregate results introduces a zero

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings:

```sql
CREATE TABLE u (a BIGINT UNSIGNED PRIMARY KEY);
CREATE TABLE t (a INT);
CREATE TABLE s (a INT);

INSERT INTO u VALUES (18446744073709551615);
INSERT INTO t VALUES (1);
INSERT INTO s VALUES (1);

SELECT CASE WHEN (
    SELECT COUNT(*) FROM t
    WHERE t.a <= ALL (
        SELECT CASE WHEN t.a IS NULL THEN s.a ELSE s.a END FROM s
    )
) THEN MAX(a) ELSE MAX(a) END FROM u
UNION
SELECT MAX(a) FROM u;
```

The issue also reproduces using the native `mysql` client, independently of the test harness.

### 2. What did you expect to see? (Required)

Exactly one row:

```text
18446744073709551615
```

Both result branches of the outer `CASE` are the same `MAX(a)` expression. Therefore, the first SELECT should return the same value as the second SELECT, regardless of the scalar subquery's result. `UNION` should remove the duplicate row.

The following equivalent control query returns the expected single row:

```sql
SELECT MAX(a) FROM u
UNION
SELECT MAX(a) FROM u;
```

### 3. What did you see instead (Required)

The reproducer returns two rows, including an unexpected `0` (row order is irrelevant):

```text
0
18446744073709551615
```

Additional observations:

- Executing the first SELECT of the reproducer by itself returns the correct value, `18446744073709551615`.
- Replacing `UNION` with `UNION ALL` also returns `0` and `18446744073709551615`, instead of two copies of `18446744073709551615`. The incorrect value therefore also occurs without duplicate elimination.
- With the same query and only the value in `u.a` changed, `9223372036854775807` produces the correct single row, while `9223372036854775808` produces two rows: `0` and `9223372036854775808`.
- Setting `tidb_enable_vectorized_expression = OFF` does not eliminate the issue.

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

Reproduced on a local UniStore instance started from the official TiDB binary. Other TiDB versions and TiKV/TiFlash deployments have not been tested.
