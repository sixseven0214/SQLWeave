# A conditional adds a leading byte to a bit value

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** confirmed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings. Use `mysql --column-type-info --binary-as-hex` to inspect the values and field metadata.

```sql
CREATE TABLE t (a BIT(8));
INSERT INTO t VALUES (x'41');

SELECT a AS direct,
       CASE WHEN a IS NOT NULL THEN a ELSE a END AS wrapped
FROM t;
```

The issue reproduces using the native `mysql` client, independently of the test harness.

### 2. What did you expect to see? (Required)

Both columns should have the same BIT width and return the same bytes:

```text
direct   wrapped
0x41     0x41
```

Both result branches of the `CASE` refer to the same `BIT(8)` column. Wrapping it in this expression should not increase its width or add a byte to its result representation.

The same expression on a `BIT(64)` column should also execute successfully.

### 3. What did you see instead (Required)

The query returns an extra leading zero byte for the CASE expression:

```text
direct   wrapped
0x41     0x0041
```

The native client's field metadata shows:

```text
             direct    wrapped
Type         BIT       BIT
Length       8         9
Max_length   1         2
```

Here, `Length` is the reported BIT width, and `Max_length` is the returned byte length.

The numeric value remains 65 for both expressions. The observed problem is the increased BIT width and changed result bytes, rather than a changed numeric value.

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
