# Materializing a set difference changes how it compares text

**Database:** SQLite · **Type:** Logic · **Status (November 2026):** fixed

## Report content

Hello SQLite developers,

The following two queries return different counts. I can reproduce this on the latest version(3.55; 3.54).

```sql
CREATE TABLE t1(a);
CREATE TABLE t2(a);
INSERT INTO t1 VALUES ('def');
INSERT INTO t2 VALUES ('DEF');

-- Returns 1, as expected.
SELECT count(*) FROM (
  SELECT a FROM t1
  EXCEPT SELECT a FROM t2
  ORDER BY a COLLATE nocase
);

-- Returns 0. Expected: 1.
WITH c AS MATERIALIZED (
  SELECT a FROM t1
  EXCEPT SELECT a FROM t2
  ORDER BY a COLLATE nocase
)
SELECT count(*) FROM c;
```

Neither column has a declared collation, so EXCEPT should distinguish 'def' from 'DEF' using BINARY. The NOCASE collation in ORDER BY should affect sorting only, but materializing the CTE appears to make it affect the EXCEPT comparison as well.

Thank you for looking into this.
