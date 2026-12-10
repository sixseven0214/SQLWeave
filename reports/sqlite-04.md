# A row ID lookup drops a match at the signed integer boundary

**Database:** SQLite · **Type:** Logic · **Status (November 2026):** fixed

## Report content

**Environment:** Reproduced on SQLite 3.54

### Schema

```sql
CREATE TABLE t(x);
INSERT INTO t(rowid, x) VALUES (-9223372036854775808, 1);
```

### Simplified Case

```sql
SELECT * FROM t WHERE rowid = -9223372036854775808.0;
-- it returns: empty result

SELECT * FROM t WHERE CASE WHEN 1 THEN rowid = -9223372036854775808.0 ELSE -1 END;
-- it returns: 1
```
