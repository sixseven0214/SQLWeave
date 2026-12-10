# Wrong result from INFORMATION_SCHEMA.COLUMNS with identical CASE branches containing OR FALSE

**Database:** MariaDB · **Type:** Logic · **Status (November 2026):** confirmed

| MariaDB Jira field | Value |
| --- | --- |
| Type | Bug |
| Status | Confirmed |
| Priority | Major |
| Resolution | Unresolved |
| Affects Version/s | 10.11, 11.4, 11.8, 12.3, 13.1, 11.8.9 |
| Fix Version/s | 10.11, 11.4, 11.8, 12.3, 13.1 |
| Component/s | Information Schema |
| Labels | wrong-result |
| Environment | Linux x86_64, MariaDB 11.8.9 binary distribution |
| Bug Category | Unexpected results |

## Report content

A query against INFORMATION_SCHEMA.COLUMNS returns an incorrect empty result when its WHERE predicate is wrapped in a CASE expression with identical branches containing OR FALSE. Both branches are equivalent to the original predicate, so the two queries should return the same row.

```sql
CREATE TABLE target (to_seconds BIGINT);
 
CREATE TABLE target (to_seconds BIGINT);
 
SELECT data_type FROM information_schema.columns WHERE column_name = 'to_seconds';
 
SELECT data_type FROM information_schema.columns WHERE CASE WHEN EXISTS ( SELECT 1 FROM information_schema.columns WHERE column_name = 'to_seconds') THEN column_name = 'to_seconds' OR FALSE ELSE column_name = 'to_seconds' OR FALSE END;
```

Actual result on 11.8.9-MariaDB:

The first query returns:

```text
data_type
bigint
```

The second query returns:

```text
Empty set
```

Expected result:

Both queries should return:

```text
data_type
bigint
```
