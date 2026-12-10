# Equivalent row-value predicates use different text comparison rules

**Database:** SQLite · **Type:** Logic · **Status (November 2026):** fixed

## Report content

SQLite version: 3.45.1 / 3.54.0 (both are reproducible)

```sql
CREATE TABLE t(a, b, c);
INSERT INTO t VALUES ('abc', 1, 'i');
INSERT INTO t VALUES ('ABC', 1, 'ii');

SELECT c FROM t WHERE (a, b) = (SELECT 'abc' COLLATE nocase, 1);
-- returns: i

SELECT c FROM t WHERE CASE WHEN 1
                            THEN (a, b) = (SELECT 'abc' COLLATE nocase, 1)
                            ELSE (a, b) = (SELECT 'abc' COLLATE nocase, 1)
                       END;
-- returns: i, ii
```

These two queries are logically identical (CASE WHEN 1 THEN X ELSE X END ≡ X) but return different results.
