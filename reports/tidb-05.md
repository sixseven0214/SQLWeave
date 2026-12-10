# Union type inference truncates a formatted UUID

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** fixed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database with default session settings:

```sql
CREATE TABLE u (a BINARY(16));
INSERT INTO u VALUES (UNHEX('7f9d04ae61b34468ac798ffcc984ab68'));

SELECT CASE WHEN a IS NOT NULL THEN BIN_TO_UUID(a) ELSE BIN_TO_UUID(a) END AS uuid
FROM u
UNION
SELECT BIN_TO_UUID(a) AS uuid FROM u;

SHOW WARNINGS;
```


### 2. What did you expect to see? (Required)

Exactly one complete, 36-character UUID:

```text
7f9d04ae-61b3-4468-ac79-8ffcc984ab68
```

Both branches of the CASE return the same `BIN_TO_UUID(a)` expression. Thus the first SELECT and the second SELECT should return the same value, and UNION should remove the duplicate row. Executing either SELECT alone returns the full UUID.

### 3. What did you see instead (Required)

The query returns a 33-character value, with the last three characters missing:

```text
7f9d04ae-61b3-4468-ac79-8ffcc984a
```

`SHOW WARNINGS` reports:

```text
Warning 1406: Data Too Long, field len 33, data len 36
```

Additional observations:

- Replacing UNION with UNION ALL returns two copies of the same truncated value, so duplicate elimination alone does not explain the result.
- `SELECT BIN_TO_UUID(a) FROM u` and `SELECT CASE WHEN a IS NOT NULL THEN BIN_TO_UUID(a) ELSE BIN_TO_UUID(a) END FROM u` each return the complete UUID.
- Explicitly casting the `BIN_TO_UUID(a)` results in both UNION branches to `CHAR(36)` returns the complete UUID without warnings.
- `EXPLAIN FORMAT='brief'` shows `cast(..., varchar(33) ...)` in both UNION projections. The warning also records an attempted conversion from 36 to 33 characters.
- The result is still truncated with `tidb_enable_vectorized_expression = OFF`.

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
