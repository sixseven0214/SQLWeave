# Wrapping a correlated scalar subquery in CASE changes its result when the outer aggregate has no matching rows

**Database:** MySQL · **Type:** Logic · **Status (November 2026):** confirmed

| MySQL bug tracker | Value |
| --- | --- |
| Status | Verified |
| Category | MySQL Server: Optimizer |
| Severity | S2 (Serious) |
| Version | 26.7.0, 26.10.0-er |
| OS | Linux |
| CPU Architecture | Any |
| Tags | Aggregate Function, subquery |

## Report content

<pre><strong>Description:</strong>
Wrapping a correlated COUNT(*) subquery in CASE WHEN TRUE THEN ... ELSE ... END changes its result when the outer aggregate query has no matching rows. The direct subquery returns NULL, while the CASE expression returns 0.

Both branches of the CASE expression are identical, so the two queries should return the same result. The difference reproduces with one table and one row.

<strong>How to repeat:</strong>
Run the following in an empty schema:

CREATE TABLE t (a INT, b INT, UNIQUE (a), INDEX (b));
INSERT INTO t VALUES (1, 1);

SELECT MAX(b) AS x, (SELECT COUNT(*) FROM t AS s WHERE s.b &lt;= t.b) AS y FROM t WHERE a = 230;

SELECT MAX(b) AS x, CASE WHEN TRUE THEN (SELECT COUNT(*) FROM t AS s WHERE s.b &lt;= t.b) ELSE (SELECT COUNT(*) FROM t AS s WHERE s.b &lt;= t.b) END AS y FROM t WHERE a = 230;

Actual result:

The first query returns (NULL, NULL). The second query returns (NULL, 0).

Expected result:

Both queries should return the same (x, y) row. The CASE condition is always true, and both branches contain the same subquery as the first query.</pre>
