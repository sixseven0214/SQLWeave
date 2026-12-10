from functools import lru_cache
import hashlib
import re


@lru_cache(maxsize=4096)
def features(sql):
    upper = sql.upper()
    result = set()
    for name, pattern in {
        "window": r"\bOVER\s*\(",
        "recursive": r"\bWITH\s+RECURSIVE\b",
        "cte": r"\bWITH\b",
        "join": r"\bJOIN\b|\bFROM\s+\w+\s*,",
        "outer_join": r"\b(LEFT|RIGHT|FULL)\b",
        "compound": r"\b(UNION|INTERSECT|EXCEPT)\b",
        "aggregate": r"\b(COUNT|SUM|AVG|MIN|MAX|TOTAL|GROUP_CONCAT)\s*\(",
        "group": r"\bGROUP\s+BY\b",
        "having": r"\bHAVING\b",
        "order": r"\bORDER\s+BY\b",
        "limit": r"\bLIMIT\b",
        "distinct": r"\bDISTINCT\b",
        "null": r"\bNULL\b",
        "collation": r"\bCOLLATE\b",
        "case": r"\bCASE\b",
        "exists": r"\bEXISTS\b",
        "subquery": r"\(\s*SELECT\b",
        "negative": r"(?<!\w)-\s*\d",
        "zero": r"(?<!\w)0(?!\w)",
    }.items():
        if re.search(pattern, upper):
            result.add(name)
    shape = re.sub(r"'(?:''|[^'])*'", "?", upper)
    shape = re.sub(r"\b\d+(?:\.\d+)?(?:E[+-]?\d+)?\b", "?", shape)
    shape = re.sub(r"\s+", " ", shape).strip()
    result.add("shape:" + hashlib.sha256(shape.encode()).hexdigest())
    return frozenset(result)


def choose(items, limit, get_features, get_identity):
    if not limit or len(items) <= limit:
        return list(items)
    decorated = [
        (item, get_features(item), hashlib.sha256(get_identity(item).encode()).digest())
        for item in items
    ]
    decorated.sort(key=lambda item: item[2])
    selected = []
    coverage = set()
    while decorated and len(selected) < limit:
        index = max(
            range(len(decorated)),
            key=lambda i: (
                sum(4 if not tag.startswith("shape:") else 1 for tag in decorated[i][1] - coverage),
            ),
        )
        item, tags, _ = decorated.pop(index)
        selected.append(item)
        coverage.update(tags)
    return selected


def choose_budget(items, byte_budget, limit, get_features, get_identity, get_size):
    if not byte_budget:
        return choose(items, limit, get_features, get_identity)
    if (not limit or len(items) <= limit) and sum(get_size(x) for x in items) <= byte_budget:
        return list(items)
    pool = [
        (x, get_features(x), get_size(x), hashlib.sha256(get_identity(x).encode()).digest())
        for x in items
    ]
    pool.sort(key=lambda x: x[3])
    result, coverage, remaining = [], set(), byte_budget
    while pool and (not limit or len(result) < limit):
        pool = [entry for entry in pool if entry[2] <= remaining]
        if not pool:
            break

        def score(index):
            _, tags, size, _ = pool[index]
            gain = sum(4 if not tag.startswith("shape:") else 1 for tag in tags - coverage)
            return (gain / max(size, 1) ** 0.5, -size)

        index = max(range(len(pool)), key=score)
        item, tags, size, _ = pool.pop(index)
        result.append(item)
        coverage.update(tags)
        remaining -= size
    return result
