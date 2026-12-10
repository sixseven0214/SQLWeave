from collections import Counter
import contextlib
from decimal import Decimal
import io
import math
import random
from types import SimpleNamespace

import sqlglot
from sqlglot import exp

from src.cte_order_fix import order_mysql_ctes
from src import evaluation_runtime as evaluation

from .duckdb_corpus import bounded_sql, check_tree, parse_sql, Unsupported


def comparable(value):
    if isinstance(value, float) and math.isnan(value):
        return ("duckdb_nan",)
    if isinstance(value, Decimal) and value.is_nan():
        return ("duckdb_nan",)
    if isinstance(value, dict):
        return ("duckdb_dict", frozenset((comparable(k), comparable(v)) for k, v in value.items()))
    if isinstance(value, list):
        return ("duckdb_list", tuple(comparable(v) for v in value))
    if isinstance(value, tuple):
        return tuple(comparable(v) for v in value)
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    hash(value)
    return value


def bag(result):
    return Counter(comparable(row) for row in result["result"])


def eligible(sql):
    try:
        tree = parse_sql(sql)
        check_tree(tree, query=True)
        if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            return False
        for node in tree.walk():
            if isinstance(node, exp.Func):
                name = (
                    node.name.upper()
                    if isinstance(node, exp.Anonymous)
                    else node.sql_name().upper()
                )
                if name.startswith("APPROX") or name in {"RESERVOIR_QUANTILE", "MODE"}:
                    return False
            if isinstance(node, exp.AggFunc):
                name = node.sql_name().upper()
                if name in {
                    "ARRAY_AGG",
                    "LIST",
                    "FIRST",
                    "LAST",
                    "ANY_VALUE",
                    "GROUP_CONCAT",
                    "ARG_MAX",
                    "ARG_MIN",
                    "ARG_MAX_NULL",
                    "ARG_MIN_NULL",
                }:
                    if not isinstance(node.this, exp.Order):
                        return False
            if isinstance(node, exp.Window):
                name = node.this.sql_name().upper() if isinstance(node.this, exp.Func) else ""
                if name in {
                    "ROW_NUMBER",
                    "LEAD",
                    "LAG",
                    "FIRST_VALUE",
                    "LAST_VALUE",
                    "NTH_VALUE",
                    "NTILE",
                }:
                    return False
                spec = node.args.get("spec")
                if spec is not None and spec.args.get("kind", "").upper() == "ROWS":
                    return False
        return True
    except (sqlglot.errors.SqlglotError, Unsupported, ValueError, TypeError):
        return False


def components(namespace):
    core = SimpleNamespace(**namespace) if isinstance(namespace, dict) else namespace

    def relation(replacer, use_cte):
        tree = replacer.ori_ast.copy()
        replacer.cte_list, replacer.cte_recursive = [], False
        if use_cte:
            with_clause = tree.args.get("with_")
            if with_clause:
                replacer.cte_list.extend(c.copy() for c in with_clause.expressions)
                replacer.cte_recursive = bool(with_clause.recursive)
                tree.set("with_", None)
            name = replacer.subquery_alias_formatter.get_cte_name()
            replacer.cte_name = name
            replacer.cte_list.append(core.cte_builder(tree, name, "duckdb"))
            return exp.Table(this=exp.to_identifier(name))
        return exp.Subquery(this=tree).as_(core.Subquery_alias_formatter.get_alias())

    class DuckMatcher(core.ASTMatcher):
        def __init__(self):
            super().__init__(db_type="duckdb")

        @staticmethod
        def _having_alias_collision(select):
            if (
                not isinstance(select, exp.Select)
                or not select.args.get("group")
                or not select.args.get("having")
            ):
                return False

            def free_column_names(expression, *, unqualified=False):
                return {
                    n.name.casefold()
                    for n in expression.walk(
                        prune=lambda n: isinstance(n, (exp.Query, exp.AggFunc, exp.Window))
                    )
                    if isinstance(n, exp.Column) and (not unqualified or not n.table)
                }

            aliases = {e.alias.casefold() for e in select.expressions if isinstance(e, exp.Alias)}
            inputs = set().union(*(free_column_names(e) for e in select.expressions))
            return bool(
                aliases & inputs & free_column_names(select.args["having"], unqualified=True)
            )

        def match_columns_select(self, node, parent):
            match = super().match_columns_select(node, parent)
            if match is None or not self._having_alias_collision(node):
                return match
            choices = [
                e
                for e in match[3]["columns_select"]
                if any(
                    isinstance(n, exp.AggFunc)
                    for n in e.walk(prune=lambda n: isinstance(n, (exp.Query, exp.Window)))
                )
            ]
            if not choices:
                return None
            return (*match[:3], {**match[3], "columns_select": choices})

        def match_int_literal(self, node, parent):
            if not isinstance(node, exp.Literal) or not node.is_int:
                return None
            current = node
            while current.parent is not None:
                ancestor = current.parent
                if isinstance(ancestor, (exp.Limit, exp.Offset, exp.WindowSpec, exp.DataType)):
                    return None
                if isinstance(ancestor, exp.UnixToTime) and current.arg_key == "scale":
                    return None
                if isinstance(ancestor, (exp.Lead, exp.Lag, exp.NthValue, exp.Ntile)):
                    return None
                if isinstance(ancestor, exp.Bracket) and (
                    node.parent is not ancestor
                    or not any(node is index for index in ancestor.expressions)
                ):
                    return None
                current = ancestor
            return super().match_int_literal(node, parent)

        def match_columns_limit_offset(self, node, parent):
            return None

        def match_columns_ordered(self, node, parent):
            if isinstance(parent, exp.Window):
                return None
            for ordered in node.expressions:
                key = ordered.this if isinstance(ordered, exp.Ordered) else ordered
                if isinstance(key, exp.Var) and key.name.upper() == "ALL":
                    return None
            return super().match_columns_ordered(node, parent)

        def match_columns_group(self, node, parent):
            if (
                node.args.get("all")
                or node.args.get("grouping_sets")
                or node.args.get("rollup")
                or node.args.get("cube")
                or any(isinstance(e, exp.Tuple) and not e.expressions for e in node.expressions)
            ):
                return None
            match = super().match_columns_group(node, parent)
            if match is not None and self._having_alias_collision(parent):
                return (*match[:3], {**match[3], "columns_group": []})
            return match

    class DuckInt(core.IntLiteralReplacer):
        def __init__(self, target):
            super().__init__(target, db_type="duckdb")

        def replacement_builder(self, target_value, use_cte=False):
            if not -(2**127) <= target_value < 2**127:
                return exp.Literal.number(target_value)
            source = relation(self, use_cte)
            count = exp.select(exp.Count(this=exp.Star())).from_(source).subquery()
            value = exp.Cast(this=count, to=exp.DataType.build("HUGEINT", dialect="duckdb"))
            difference = target_value - self.picked_case.result_lines
            if difference > 0:
                value = exp.Add(this=value, expression=exp.Literal.number(difference))
            elif difference < 0:
                value = exp.Sub(this=value, expression=exp.Literal.number(-difference))
            kind = (
                "INTEGER"
                if -(2**31) <= target_value < 2**31
                else ("BIGINT" if -(2**63) <= target_value < 2**63 else "HUGEINT")
            )
            return exp.Cast(
                this=exp.Paren(this=value), to=exp.DataType.build(kind, dialect="duckdb")
            )

    class DuckLogic(core.LogicReplacer):
        def __init__(self, target, table_columns_map=None):
            super().__init__(target, db_type="duckdb", table_columns_map=table_columns_map)

        def get_random_column(self):
            choices = [x for x in self.avaliable_columns if x.count(".") == 1]
            if not choices:
                return exp.Null()
            table, column = random.choice(choices).split(".", 1)
            return exp.column(column, table=table, quoted=True)

        def get_random_exp(self, depth=0, max_depth=3):
            return exp.Is(this=self.get_random_column(), expression=exp.Null())

        def predicate(self, truth):
            if self.from_exp is None:
                self.from_exp = relation(self, False)
            if self.avaliable_columns and random.random() < 0.5:
                test = self.get_random_exp()
                operation = exp.Or if truth else exp.And
                return exp.Paren(this=operation(this=test.copy(), expression=exp.Not(this=test)))
            count = exp.select(exp.Count(this=exp.Star())).from_(self.from_exp.copy()).subquery()
            operation = exp.EQ if truth else exp.NEQ
            return operation(
                this=count, expression=exp.Literal.number(self.picked_case.result_lines)
            )

        def get_random_true_expression(self):
            return self.predicate(True)

        def get_random_false_expression(self):
            return self.predicate(False)

        def case_when_builder(self, target_exp):
            return exp.Case(
                ifs=[exp.If(this=self.get_random_true_expression(), true=target_exp.copy())],
                default=target_exp.copy(),
            )

        def replacement_builder(self, target_value=None, strategy=None, use_cte=False):
            evaluation.note_strategy(strategy or core.Strategy.LOGIC_AND)
            evaluation.note_bindings(self)
            if not evaluation.composition_enabled():
                return evaluation.local_replacement(
                    self, target_value, strategy or core.Strategy.LOGIC_AND
                )
            self.from_exp = relation(self, use_cte)
            strategy = strategy or core.Strategy.LOGIC_AND
            if strategy == core.Strategy.LOGIC_REDUNDANT and target_value is not None:
                return self.case_when_builder(target_value)
            truth = strategy != core.Strategy.LOGIC_OR
            predicate = self.predicate(truth)
            if target_value is None:
                return predicate
            operation = exp.And if truth else exp.Or
            return operation(this=target_value.copy(), expression=predicate)

    class DuckFrom(core.FromClauseReplacer):
        def __init__(self, target):
            super().__init__(target, db_type="duckdb")

        def replacement_builder(self, use_cte=False, join_type="cross"):
            return (
                exp.select(exp.Count(this=exp.Star()))
                .from_(relation(self, use_cte))
                .subquery()
                .as_(core.Subquery_alias_formatter.get_alias())
            )

    def matcher():
        result = DuckMatcher()
        result.register_matcher(result.match_int_literal)
        result.register_matcher(result.match_logic_expr)
        result.register_matcher(result.match_columns_family)
        return result

    @bounded_sql
    def transform(sql, donor, columns, replace_prob, iter_each):
        replacements = {
            "int_literal": DuckInt(donor),
            "logic_expr": DuckLogic(donor, columns),
            "from_clause": DuckFrom(donor),
            "select_without_union": core.CompoundReplacer(donor, db_type="duckdb"),
            "other": DuckLogic(donor, columns),
        }
        transformer = core.QueryTransformer(
            matcher(),
            replacements,
            replace_prob=replace_prob,
            max_iters=iter_each,
            table_columns_map=columns,
            db_type="duckdb",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            result = transformer.transform(sql)
        order_mysql_ctes(result)
        return (
            result.sql(dialect="duckdb", unsupported_level=sqlglot.ErrorLevel.RAISE),
            transformer.last_mutation,
        )

    return SimpleNamespace(
        matcher=matcher,
        IntLiteralReplacer=DuckInt,
        LogicReplacer=DuckLogic,
        FromClauseReplacer=DuckFrom,
        transform=transform,
    )
