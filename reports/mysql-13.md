# \`IN (SELECT NULL WHERE tautology) IS TRUE\` returns NULL instead of 0

**Database:** MySQL · **Type:** Logic · **Status (November 2026):** confirmed

| MySQL bug tracker | Value |
| --- | --- |
| Status | Verified |
| Category | MySQL Server: Optimizer |
| Severity | S2 (Serious) |
| Version | 8.0.46, 8.4.11, 9.7.2, 26.07 |
| OS | Linux |
| CPU Architecture | Any |
| Tags | IN clause, OR |

## Report content

<pre><strong>Description:</strong>
Adding an always-true `WHERE` condition to a tableless subquery changes the value returned by `IS TRUE`. Both subqueries below return one row containing `NULL`, so the two queries should produce the same result. 

<strong>How to repeat:</strong>
```sql
DROP TABLE IF EXISTS t1;
CREATE TABLE t1 (id INT);
INSERT INTO t1 VALUES (1), (2), (3), (4), (5);
ANALYZE TABLE t1;

SELECT id, id IN (SELECT NULL) IS TRUE AS result
FROM t1;

SELECT id, id IN (SELECT NULL WHERE TRUE) IS TRUE AS result
FROM t1;
```

Actual result:

The first query returns `result = 0` for all five IDs. The second query returns `result = NULL` for all five IDs.

Expected result:

The second query should also return `result = 0` for all five IDs. Its `WHERE` condition is true, so its subquery still returns one `NULL`. For a non-NULL `id`, the `IN` expression is `NULL`, and `NULL IS TRUE` is `0`.</pre>
