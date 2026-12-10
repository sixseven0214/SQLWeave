# CASE with identical COUNT(*) branches makes a nested empty-input aggregate predicate return NULL instead of TRUE

**Database:** MariaDB · **Type:** Logic · **Status (November 2026):** confirmed

| MariaDB Jira field | Value |
| --- | --- |
| Type | Bug |
| Status | Confirmed |
| Priority | Major |
| Resolution | Unresolved |
| Affects Version/s | 10.11, 11.4, 11.8, 12.3, 13.1, 11.8.9 |
| Fix Version/s | 10.11, 11.4, 11.8, 12.3, 13.1 |
| Component/s | Optimizer |
| Labels | wrong-result |
| Environment | Linux x86_64, MariaDB 11.8.9 binary distribution |

## Report content

While testing MariaDB 11.8.9, I came across an interesting result discrepancy involving a user variable (@v) in a nested COUNT(*) query. Two equivalent forms return different results: one returns a row, while the other returns an empty set. The reduced test case is shown below.

```sql
CREATE TABLE t (a INT) ENGINE=InnoDB;
SET @v = '';
 
SELECT 1 AS result
WHERE (
SELECT COUNT() = (
(SELECT COUNT() FROM (SELECT 1) d) - 1
)
FROM t
);
 
SELECT 1 AS result
WHERE (
SELECT COUNT() = (
(
SELECT CASE
WHEN (SELECT COUNT() FROM (SELECT @v AS a) s)
THEN COUNT()
ELSE COUNT()
END
FROM (SELECT 1) d
) - 1
)
FROM t
);
```

Actual result on 11.8.9-MariaDB:

The first query returns:

```text
result
1
```

The second query returns:

```text
Empty set
```

Expected result:

Both queries should return one row:

```text
result
1
```
