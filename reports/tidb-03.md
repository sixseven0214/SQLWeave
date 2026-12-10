# Measuring a bit value fails after a conditional wrapper

**Database:** TiDB · **Type:** Error · **Status (November 2026):** confirmed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings:

```sql
CREATE TABLE t (a BIT(1));
INSERT INTO t VALUES (1);

SELECT LENGTH(a) FROM t;

SELECT LENGTH(
    CASE WHEN a IS NOT NULL THEN a ELSE a END
) FROM t;
```

The issue reproduces using the native `mysql` client, independently of the test harness.

### 2. What did you expect to see? (Required)

Both SELECT statements should succeed and return one row containing `1`.

Both result branches of the CASE expression refer to the same BIT column. Applying LENGTH to this expression should not produce an internal evaluation error.

### 3. What did you see instead (Required)

The first SELECT succeeds and returns `1`. The second SELECT fails:

```text
ERROR 1105 (HY000): baseBuiltinFunc.vecEvalString() should never be called, please contact the TiDB team for help
```

Disabling vectorized expression evaluation does not resolve the issue:

```sql
SET tidb_enable_vectorized_expression = OFF;

SELECT LENGTH(
    CASE WHEN a IS NOT NULL THEN a ELSE a END
) FROM t;
```

```text
ERROR 1105 (HY000): baseBuiltinFunc.evalString() should never be called, please contact the TiDB team for help
```

Related to [TiDB-02](tidb-02.md): **CASE expression increases BIT result width and returns an extra leading zero byte**.

Both reports involve CASE expressions whose result branches reference the same BIT column.  They may share a root cause, but this has not been confirmed.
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
