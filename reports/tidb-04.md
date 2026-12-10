# A clustered character key disappears from a Cascades scan

**Database:** TiDB · **Type:** Logic · **Status (November 2026):** confirmed

## Report content

### 1. Minimal reproduce step (Required)

Run the following statements in a fresh, empty database:

```sql
CREATE TABLE native_t (a CHAR(2) PRIMARY KEY CLUSTERED);
INSERT INTO native_t VALUES ('AB'), ('CD');

SET tidb_enable_cascades_planner = ON;

SELECT * FROM native_t ORDER BY a;
SELECT COUNT(*) FROM native_t;
SELECT (SELECT COUNT(*) FROM native_t);

SET tidb_enable_cascades_planner = OFF;

SELECT * FROM native_t ORDER BY a;
SELECT COUNT(*) FROM native_t;
```

The issue reproduces using the native `mysql` client, independently of the test harness. Apart from explicitly toggling `tidb_enable_cascades_planner`, the reproducer uses default session settings.

### 2. What did you expect to see? (Required)

With Cascades either enabled or disabled:

- `SELECT * FROM native_t ORDER BY a` should return two rows: `AB` and `CD`.
- `SELECT COUNT(*) FROM native_t` should return `2`.
- `SELECT (SELECT COUNT(*) FROM native_t)` should also return `2`.

Changing the optimizer setting or wrapping COUNT(*) in a scalar subquery should not change the result.

### 3. What did you see instead (Required)

With `tidb_enable_cascades_planner = ON`:

```sql
SELECT * FROM native_t ORDER BY a;
-- Empty set

SELECT COUNT(*) FROM native_t;
-- 0

SELECT (SELECT COUNT(*) FROM native_t);
-- 2
```

After setting `tidb_enable_cascades_planner = OFF` in the same session, without changing the data:

```sql
SELECT * FROM native_t ORDER BY a;
-- AB
-- CD

SELECT COUNT(*) FROM native_t;
-- 2
```

The direct COUNT(*) and the scalar-subquery COUNT(*) therefore disagree even within the same session with Cascades enabled.

Additional observations from separate control tables:

- The issue also reproduces with an additional VARCHAR column and a secondary index; neither is required by the minimal reproducer.
- A CHAR(2) primary key explicitly declared NONCLUSTERED returns the correct rows and count with Cascades enabled.
- A single-column INT clustered primary key and a two-column INT clustered primary key return the correct rows and count in the tested cases.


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
