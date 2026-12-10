# A correlated aggregate is rejected while preparing a compound query

**Database:** SQLite · **Type:** Error · **Status (November 2026):** fixed

## Report content

**Environment:** Reproduced on SQLite 3.45.1 and SQLite 3.54, identical error text/position on both.
 **Note:** Error occurs at `prepare` time — reproducible on empty tables, independent of data.

##### Schema

```sql
CREATE TABLE t0(c1, c2);
CREATE TABLE t1(c3, c4);
```

##### Case A — executes normally

```sql
SELECT count(*) FROM t0 WHERE EXISTS(
  SELECT 1 FROM t1 GROUP BY c3 HAVING (
    SELECT COUNT(*) FROM (
      SELECT 1
      UNION ALL
      SELECT SUM(DISTINCT c1)
    )
  )
);
```

**Result:** `0` (no error)

##### Case B — fails (only difference: an unrelated/tautological `WHERE` added to the first arm of `UNION ALL`)

```sql
SELECT count(*) FROM t0 WHERE EXISTS(
  SELECT 1 FROM t1 GROUP BY c3 HAVING (
    SELECT COUNT(*) FROM (
      SELECT 1 WHERE ((t0.c2) OR NOT (t0.c2) OR (t0.c2) IS NULL)
      UNION ALL
      SELECT SUM(DISTINCT c1)
    )
  )
);
```

**Result:**

```
Parse error: misuse of aggregate: SUM()
```
