import heapq

from sqlglot import exp


class CTEOrderError(ValueError):
    pass


def _name(cte):
    name = cte.alias
    if not name:
        raise CTEOrderError("CTE has no name")
    return name.casefold()


def _free_relation_names(expression):
    names = set()
    stack = [(expression, frozenset())]
    while stack:
        node, bound = stack.pop()
        if isinstance(node, exp.Table):
            if isinstance(node.this, exp.Identifier) and not node.db and not node.catalog:
                name = node.name.casefold()
                if name not in bound:
                    names.add(name)

        inner_with = node.args.get("with_")
        body_bound = bound
        if isinstance(inner_with, exp.With):
            visible = set(bound)
            for cte in inner_with.expressions:
                cte_name = _name(cte)
                definition_bound = visible | ({cte_name} if inner_with.recursive else set())
                stack.append((cte.this, frozenset(definition_bound)))
                visible.add(cte_name)
            body_bound = frozenset(visible)

        for key, value in node.args.items():
            if key == "with_":
                continue
            children = value if isinstance(value, list) else [value]
            for child in children:
                if isinstance(child, exp.Expression):
                    stack.append((child, body_bound))
    return names


def _order_one_with(with_clause):
    ctes = list(with_clause.expressions)
    by_name = {}
    position = {}
    for index, cte in enumerate(ctes):
        name = _name(cte)
        if name in by_name:
            raise CTEOrderError(f"Duplicate CTE name: {cte.alias}")
        by_name[name] = cte
        position[name] = index

    dependencies = {}
    dependents = {name: [] for name in by_name}
    for name, cte in by_name.items():
        deps = _free_relation_names(cte.this) & by_name.keys()
        if name in deps:
            if not with_clause.recursive:
                raise CTEOrderError(f"CTE {cte.alias} references itself without WITH RECURSIVE")
            deps.remove(name)
        dependencies[name] = deps
        for dependency in deps:
            dependents[dependency].append(name)

    ready = [(position[name], name) for name, deps in dependencies.items() if not deps]
    heapq.heapify(ready)
    ordered = []
    while ready:
        _, name = heapq.heappop(ready)
        ordered.append(by_name[name])
        for dependent in dependents[name]:
            dependencies[dependent].remove(name)
            if not dependencies[dependent]:
                heapq.heappush(ready, (position[dependent], dependent))

    if len(ordered) != len(ctes):
        blocked = [by_name[name].alias for name, deps in dependencies.items() if deps]
        raise CTEOrderError(
            "Cyclic CTE dependencies (or blocked by a cycle): " + ", ".join(blocked)
        )
    with_clause.set("expressions", ordered)


def order_mysql_ctes(ast):
    for node in reversed(list(ast.walk())):
        if isinstance(node, exp.With):
            _order_one_with(node)
    return ast


def merge_transform_ctes(ast, cte_list=None, cte_recursive=False, *, db_type="mysql"):
    if cte_list:
        current = ast.args.get("with_")
        merged_with = current.copy() if current is not None else exp.With(expressions=[])
        merged = list(merged_with.expressions)
        by_name = {}
        for cte in merged:
            name = _name(cte)
            if name in by_name:
                raise CTEOrderError(f"Duplicate CTE name: {cte.alias}")
            by_name[name] = cte
        for cte in cte_list:
            name = _name(cte)
            if name in by_name:
                if by_name[name] != cte:
                    raise CTEOrderError(f"Conflicting CTE definitions: {cte.alias}")
                continue
            copied = cte.copy()
            merged.append(copied)
            by_name[name] = copied
        merged_with.set("expressions", merged)
        merged_with.set("recursive", bool(cte_recursive or merged_with.recursive))
        ast.set("with_", merged_with)

    if db_type.lower() == "mysql":
        order_mysql_ctes(ast)
    if cte_list:
        cte_list.clear()
    return ast
