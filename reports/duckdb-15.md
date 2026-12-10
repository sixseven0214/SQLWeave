# A list conversion depends on how its input vector is stored

**Database:** DuckDB · **Type:** Error · **Status (November 2026):** fixed

## Report content

### What happens?

A correlated subquery containing `DISTINCT TRY_CAST(test_vector AS INT[2])` over `TEST_VECTOR_TYPES(NULL::INT[])` triggers an INTERNAL Error.

The outer input contains only four integers. Removing the correlated predicate returns the expected four rows. The predicate is true for every outer row.

The issue also reproduces with `PRAGMA disable_optimizer`.

This reproduction uses the built-in `TEST_VECTOR_TYPES` testing function. Passing `all_flat := TRUE` avoids the error.

### To Reproduce

No tables or extensions are required. Run in a fresh connection:

[Failing query omitted from this copy.]

Actual result:

```text
INTERNAL Error: VectorBuffer::SetVectorSize can only be used for flat or constant vectors, other vector types have their size set on creation
```

Expected result, with row order unspecified:

```text
a
0
1
2
3
```

The following control query returns those four rows:

[Control query omitted from this copy.]

In a fresh connection, changing the failing query's function call to the following also returns the expected four rows:

```sql
TEST_VECTOR_TYPES(NULL::INT[], all_flat := TRUE)
```

### OS:

Ubuntu 22.04.5 LTS, x86_64

### DuckDB Version:

v2.1.0-dev1962-gc011f472385e, commit c011f472385e3a3f00ad07aa3d00bcd51e4e923f

### DuckDB Client:

Python 3.12.7, locally built DuckDB Python package

### Hardware:

_No response_

### Did you include all relevant configuration (e.g., CPU architecture, Linux distribution) to reproduce the issue?

- [x] Yes, I have

### Did you include all code required to reproduce the issue?

- [x] Yes, I have

### Did you include all relevant data sets for reproducing the issue?

Yes
