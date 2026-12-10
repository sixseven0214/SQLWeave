# SELECT DISTINCT with LIKE returns an empty result when using index for group-by with trailing-space-equivalent values

**Database:** MariaDB · **Type:** Logic · **Status (November 2026):** confirmed

| MariaDB Jira field | Value |
| --- | --- |
| Type | Bug |
| Status | Confirmed |
| Priority | Major |
| Resolution | Unresolved |
| Affects Version/s | 10.11, 11.4, 11.8, 12.3, 13.1, 13.2, 13.3, 11.8.9 |
| Fix Version/s | 10.11, 11.4, 11.8, 12.3, 13.1, 13.2 |
| Component/s | Optimizer |
| Labels | wrong-result |
| Environment | Linux x86_64, MariaDB 11.8.9 binary distribution |
| Affects ES Version/s | 10.6, 11.4, 11.8, 12.3 |
| Bug Category | Unexpected results |

## Report content

SELECT DISTINCT incorrectly returns an empty result for a LIKE predicate when an indexed VARCHAR column contains two values differing only by a trailing space.

The issue reproduces when the value with a trailing space is inserted first. Ignoring the index returns the expected row.

Reproducer:

```sql
CREATE TABLE t (
v VARCHAR(20),
KEY(v)
) ENGINE=InnoDB
CHARACTER SET=latin1
COLLATE=latin1_swedish_ci;
 
INSERT INTO t VALUES ('a '), ('a');
 
SELECT DISTINCT v FROM t WHERE v LIKE 'a';
 
SELECT DISTINCT v FROM t IGNORE INDEX(v) WHERE v LIKE 'a';
 
EXPLAIN SELECT DISTINCT v FROM t WHERE v LIKE 'a';
```

Actual result on 11.8.9-MariaDB:

The first query returns an empty result:

```text
Empty set
```

The query with IGNORE INDEX returns:

```text
v
a
```

The execution plan for the first query is:

```text
id  select_type  table  type   possible_keys  key  key_len  ref   rows  Extra
1   SIMPLE       t      range  v              v    23       NULL  1     Using where; Using index for group-by
```

Expected result:

Both queries should return one row containing 'a':

```text
v
a
```
