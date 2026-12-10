# A correlated limit expression is rejected during name resolution

**Database:** SQLite · **Type:** Error · **Status (November 2026):** pending

## Report content

I came across some unexpected behavior when using a subquery in a LIMIT clause and wanted to raise it for discussion.

**Example:**

```sql
SELECT 1 AS x WHERE (SELECT 1 LIMIT (SELECT 1 WHERE x));
```

This returns: `Error: no such column: x`

According to the [LIMIT clause documentation](https://sqlite.org/lang_select.html#limitoffset):

> "Any scalar expression may be used in the LIMIT clause, so long as it evaluates to an integer or a value that can be losslessly converted to an integer."

The subquery `(SELECT 1 WHERE x)` appears to qualify as a scalar expression under this definition, so we would expect it to be accepted. The error message `no such column: x` is also somewhat confusing here — it suggests a name resolution issue rather than any restriction on what expressions are allowed in LIMIT.

A related thread from 2020 touched on similar behavior: [link omitted] — but it doesn't seem to have led to any documentation update.
