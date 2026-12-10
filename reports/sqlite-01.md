# An out-of-range sort position is accepted in a compound query

**Database:** SQLite · **Type:** Error · **Status (November 2026):** pending

## Report content

### Summary

When an integer literal used in `ORDER BY` exceeds `INT32_MAX` (2147483647), Sqlite bypasses the expected "out of range" validation and cause the query to execute silently when it should be rejected as invalid.

#### Minimal Reproducible Examples

SQLite Version：3.54.0

##### **CASE 1: query executes silently, should be rejected**

```sqlite
SELECT 2147483649 UNION SELECT 'x' ORDER BY 2147483649;
```

Actual output:

```sqlite
2147483649
x
```

Expected output:

```sqlite
Parse error: 1st ORDER BY term out of range - should be between 1 and 1
```

##### CASE 2: Correct behavior

```sqlite
-- Same structure but the literal is absent from the SELECT list.
SELECT 1 UNION SELECT 'x' ORDER BY 2147483649;
-- Semantically identical to Case 1, but written as an expression.
SELECT 2147483648 + 1 UNION SELECT 'x' ORDER BY 2147483649;
```

Actual output:

```sqlite
Parse error: 1st ORDER BY term does not match any column in the result set
```
