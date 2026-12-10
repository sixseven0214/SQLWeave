import copy
import enum
import json
import os
import random
import shutil
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from copy import deepcopy
import sqlglot
from sqlglot import exp
import logging
from abc import ABC, abstractmethod
import re
from src.extractor.Connection import Sqlite3Connection, ConnectionPool
from src.extractor.specimen import Specimen, SpecimenSampler
from src.LoggerAdapter import LoggerManager
from src.ResultValidation import ResultValidationHelper
from src.utils.randFamily import (
    replaceRandomWithSpecificValue,
    randInt,
    randFloat,
    randBlob,
    randString,
)
from src.cte_order_fix import merge_transform_ctes
from src import evaluation_runtime as evaluation


class SQLParseSkip(Exception):
    pass


def name_with_suffix(name: str, suffix: str) -> str:
    nameStrPart = name.strip('"').strip("'")
    if (
        nameStrPart == "sqlite_master"
        or nameStrPart == "sqlite_temp_master"
        or nameStrPart == "sqlite_schema"
        or (nameStrPart == "sqlite_temp_schema")
        or (nameStrPart == "sqlite_stat1")
        or nameStrPart.endswith("_segdir")
    ):
        return name
    if name.startswith('"') and name.endswith('"') or (name.startswith("'") and name.endswith("'")):
        return f'"{name[1:-1]}_{suffix}"'
    else:
        return f"{name}_{suffix}"


def format_table_suffix(query: str, suffix: str, in_trigger=False, db_type="sqlite") -> str:
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.duckdb_corpus import suffix_sql

        return suffix_sql(query, suffix)
    if db_type.lower() == "mysql":
        return _format_mysql_table_suffix(query, suffix)
    if "ALTER TABLE" in query:
        pattern1 = "ALTER\\s+TABLE\\s+(\"[^\"]+\"|\\'[^\\']+\\'|\\S+)\\s+RENAME\\s+TO\\s+(\"[^\"]+\"|\\'[^\\']+\\'|\\S+);"
        pattern2 = "ALTER\\s+TABLE\\s+(\"[^\"]+\"|\\'[^\\']+\\'|\\S+)"
        mathch_alter = re.search(pattern2, query, re.IGNORECASE)
        if mathch_alter:
            table_name = mathch_alter.group(1)
            match_rename = re.search(pattern1, query, re.IGNORECASE)
            if match_rename:
                new_table_name = match_rename.group(2)
                return query.replace(table_name, name_with_suffix(table_name, suffix), 1).replace(
                    new_table_name, name_with_suffix(new_table_name, suffix), 1
                )
            else:
                return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif query.upper().startswith("UPDATE") or (
        query.upper().startswith("WITH") and "UPDATE" in query.upper()
    ):
        pattern = "UPDATE\\s+(?:OR\\s+\\w+\\s+)?(\"[^\"]+\"|\\'[^\\']+\\'|\\S+)"
        match_update = re.search(pattern, query, re.IGNORECASE)
        if match_update:
            with_part = query[: query.upper().find("UPDATE")] + "SELECT MEANINGLESSEND"
            table_name = match_update.group(1)
            if with_part:
                return format_table_suffix(with_part, suffix)[:-21] + query[
                    match_update.start() :
                ].replace(table_name, name_with_suffix(table_name, suffix), 1)
            return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif query.upper().startswith("REPLACE") or (
        query.upper().startswith("WITH")
        and "REPLACE" in query.upper()
        and ("INSERT OR REPLACE" not in query.upper())
    ):
        pattern = "REPLACE\\s+INTO\\s+(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)"
        match_replace = re.search(pattern, query, re.IGNORECASE)
        if match_replace:
            with_part = query[: query.upper().find("REPLACE")] + "SELECT MEANINGLESSEND"
            table_name = match_replace.group(1)
            if with_part:
                return format_table_suffix(with_part, suffix)[:-21] + query[
                    match_replace.start() :
                ].replace(table_name, name_with_suffix(table_name, suffix), 1)
            return query.replace(table_name, name_with_suffix(table_name, suffix), 1)
    elif (
        query.startswith("CREATE TRIGGER")
        or query.startswith("CREATE TEMP TRIGGER")
        or query.startswith("CREATE TEMPORARY TRIGGER")
    ):
        pattern = "CREATE\\s+(?:TEMP|TEMPORARY)?\\s*TRIGGER\\s*(?:IF\\s+NOT\\s+EXISTS\\s*)?(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)\\s+.*?ON\\s+(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)\\s+(.*?)BEGIN\\n?\\s*([\\s\\S]*?)\\n?\\s*END\\s*;?"
        match = re.search(pattern, query, re.IGNORECASE | re.DOTALL)
        if match:
            trigger_name = match.group(1)
            table_name = match.group(2)
            before_begin = match.group(3)
            trigger_body = match.group(4)
            new_trigger_name = name_with_suffix(trigger_name, suffix)
            new_table_name = name_with_suffix(table_name, suffix)
            new_trigger_body = format_table_suffix(trigger_body, suffix, in_trigger=True)
            return (
                query[: match.start(1)]
                + new_trigger_name
                + query[match.end(1) : match.start(2)]
                + new_table_name
                + " "
                + before_begin
                + " BEGIN "
                + new_trigger_body.strip().strip(";")
                + "; END"
                + query[match.end(4) + match.start(4) :]
            )
        return query
    elif query.startswith("CREATE INDEX") or query.startswith("CREATE UNIQUE INDEX"):
        pattern = "CREATE\\s+(?:UNIQUE\\s+)?INDEX\\s+(?:IF\\s+NOT\\s+EXISTS\\s+)?(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)\\s+ON\\s+(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)"
        match = re.search(pattern, query, re.IGNORECASE)
        if match and "." in match.group(1):
            index_name = match.group(1)
            table_name = match.group(2)
            new_index_name = name_with_suffix(index_name, suffix)
            new_table_name = name_with_suffix(table_name, suffix)

            def replace_group(text, group_span, replacement):
                return text[: group_span[0]] + replacement + text[group_span[1] :]

            query = replace_group(query, match.span(1), new_index_name)
            match_after_index = re.search(pattern, query, re.IGNORECASE)
            if match_after_index:
                query = replace_group(query, match_after_index.span(2), new_table_name)
            return query
        else:
            index_name = match.group(1)
            new_index_name = name_with_suffix(index_name, suffix)
            query = query.replace(index_name, new_index_name, 1)
    elif query.startswith("REINDEX"):
        pattern = "REINDEX\\s+((\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+))"
        match = re.search(pattern, query, re.IGNORECASE)
        ignore_case_list = ["BINARY", "NOCASE", "RTRIM"]
        if match and match.group(1).upper() not in ignore_case_list:
            table_name = match.group(1)
            new_table_name = name_with_suffix(table_name, suffix)
            return query.replace(table_name, new_table_name, 1)
        else:
            return query
    elif query.startswith("PRAGMA"):
        return query
    try:
        tree = sqlglot.parse_one(query, read="sqlite")
    except sqlglot.ParseError as e:
        logger = logging.getLogger(__name__)
        logger.warning("Parse error found in: {}, error messages: {}".format(query, e))
        if (
            query.startswith("CREATE TABLE")
            or query.startswith("CREATE TEMP TABLE")
            or query.startswith("CREATE TEMPORARY TABLE")
            or query.startswith("CREATE VIRTUAL TABLE")
        ):
            pattern = "CREATE\\s+(?:TEMP|TEMPORARY|VIRTUAL\\s+)?TABLE\\s+(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)"
            match = re.search(pattern, query, re.IGNORECASE)
            if match:
                table_name = match.group(1)
                new_table_name = name_with_suffix(table_name, suffix)
                return query.replace(table_name, new_table_name, 1)
        elif query.startswith("PRAGMA"):
            return query
        raise SQLParseSkip()
    if isinstance(tree, exp.Command):
        if query.startswith("CREATE TABLE") or query.startswith("CREATE TEMP TABLE"):
            pattern = "CREATE\\s+(?:TEMP\\s+)?TABLE\\s+(\"[^\"]+\"|\\'[^\\']+\\'|[\\w\\.]+)"
            match = re.search(pattern, query, re.IGNORECASE)
            if match:
                table_name = match.group(1)
                new_table_name = name_with_suffix(table_name, suffix)
                return query.replace(table_name, new_table_name, 1)
    for node in tree.walk():
        if isinstance(node, exp.Table) and isinstance(
            node.this, sqlglot.expressions.core.Identifier
        ):
            table_name = node.this
            if node.alias:
                node.set("alias", name_with_suffix(str(node.alias), suffix))
            if not in_trigger or (
                str(node.this.name).upper() != "OLD" and str(node.this.name).upper() != "NEW"
            ):
                node.set("this", name_with_suffix(str(table_name), suffix))
            else:
                pass
        if isinstance(node, exp.TableAlias) and node.parent and isinstance(node.parent, exp.CTE):
            table_name = node.this
            node.set("this", name_with_suffix(str(table_name), suffix))
        if isinstance(node, exp.Column) and node.args.get("table") is not None:
            table_name = node.args.get("table")
            if in_trigger and (
                str(table_name).upper() == "OLD" or str(table_name).upper() == "NEW"
            ):
                continue
            else:
                node.set("table", name_with_suffix(str(table_name), suffix))
    return tree.sql(dialect="sqlite")


def _format_mysql_table_suffix(query: str, suffix: str) -> str:
    from sqlglot.optimizer.scope import traverse_scope

    try:
        tree = sqlglot.parse_one(query, read="mysql")
    except sqlglot.errors.ParseError as error:
        raise SQLParseSkip(query) from error
    if tree is None or isinstance(tree, exp.Command):
        raise SQLParseSkip(query)
    if isinstance(tree, exp.Set):
        return query

    def suffixed_identifier(identifier):
        new_name = f"{identifier.name}_{suffix}"
        if len(new_name) > 64:
            raise SQLParseSkip("MySQL table name exceeds 64 characters")
        result = identifier.copy()
        result.set("this", new_name)
        return result

    if isinstance(tree, exp.Drop) and tree.args.get("kind") == "INDEX":
        target = tree.args.get("cluster")
        if target is None or not isinstance(target.this, exp.Identifier):
            raise SQLParseSkip(query)
        target.set("this", suffixed_identifier(target.this))
        return tree.sql(dialect="mysql")
    if isinstance(tree, (exp.Create, exp.Drop)) and tree.args.get("kind") not in {
        "TABLE",
        "VIEW",
        "INDEX",
    }:
        return query
    scopes = list(traverse_scope(tree))
    cte_refs = set()
    for scope in scopes:
        for table in scope.tables:
            source = scope.sources.get(table.alias_or_name)
            if source is not None and (not isinstance(source, exp.Table)):
                cte_refs.add(id(table))
    renamed = {}
    dml_sources = {}
    if isinstance(tree, (exp.Update, exp.Delete)):
        for table in tree.find_all(exp.Table):
            if table.find_ancestor(exp.Select) is None:
                dml_sources[table.alias_or_name] = table
    for table in tree.find_all(exp.Table):
        if (
            id(table) in cte_refs
            or not isinstance(table.this, exp.Identifier)
            or table.db.lower() in {"mysql", "information_schema", "performance_schema", "sys"}
        ):
            continue
        if table.parent is tree and table.arg_key == "tables" and isinstance(tree, exp.Delete):
            source = dml_sources.get(table.name)
            if source is not table and source is not None and source.alias:
                continue
        identifier = suffixed_identifier(table.this)
        renamed[id(table)] = identifier.name
        table.set("this", identifier)
    for scope in scopes:
        for column in scope.columns:
            source = scope.sources.get(column.table)
            if isinstance(source, exp.Table) and (not source.alias) and (id(source) in renamed):
                identifier = column.args["table"].copy()
                identifier.set("this", renamed[id(source)])
                column.set("table", identifier)
    for column in tree.find_all(exp.Column):
        if column.find_ancestor(exp.Select) is None:
            source = dml_sources.get(column.table)
            if source is not None and (not source.alias) and (id(source) in renamed):
                identifier = column.args["table"].copy()
                identifier.set("this", renamed[id(source)])
                column.set("table", identifier)
    return tree.sql(dialect="mysql")


def add_outer_aliases_only(query: str, db_type="sqlite") -> bool | str:
    try:
        tree = sqlglot.parse_one(query, read=db_type)
    except sqlglot.ParseError as e:
        logger = logging.getLogger(__name__)
        logger.warning("Parse error found in: {}, error messages: {}".format(query, e))
        raise SQLParseSkip()
    except Exception as e:
        logger = logging.getLogger(__name__)
        logger.critical(
            "Sqlglot corrupted by unsupported syntax in: {}, error messages: {}".format(query, e)
        )
        raise SQLParseSkip()
    if not isinstance(tree, exp.Select):
        outer_select = tree.find(exp.Select)
    else:
        outer_select = tree
    if outer_select is None:
        return query
    exprs = outer_select.expressions or []
    if len(exprs) == 1 and isinstance(exprs[0], exp.Star):
        return False
    new_exprs = []
    for i, e in enumerate(outer_select.expressions, start=1):
        alias_name = f"col{i}"
        if isinstance(e, exp.Star) or (
            isinstance(e.this, exp.Star) and (not isinstance(e, exp.Count))
        ):
            new_exprs.append(e)
            continue
        if isinstance(e, exp.Alias):
            new_exprs.append(e.this.as_(alias_name))
        else:
            new_exprs.append(e.as_(alias_name))
    outer_select.set("expressions", new_exprs)
    return tree.sql(dialect=db_type)


class ASTMatcher:
    built_in_aggregate_functions = {
        "COUNT",
        "SUM",
        "AVG",
        "MIN",
        "MAX",
        "GROUP_CONCAT",
        "MEDIAN",
        "PERCENTILE",
        "PERCENTILE_CONT",
        "PERCENTILE_DISC",
        "STRING_AGG",
        "TOTAL",
    }

    def __init__(self, db_type="sqlite"):
        self.db_type = db_type.lower()
        self.matchers = []

    def register_matcher(self, matcher):
        self.matchers.append(matcher)

    def find_matches(self, ast):
        results = []
        for item in ast.walk():
            if isinstance(item, tuple) or isinstance(item, list):
                node = item[0]
            else:
                node = item
            parent = getattr(node, "parent", None)
            for matcher in self.matchers:
                match = matcher(node, parent)
                if match is not None:
                    results.append(match)
        if not evaluation.composition_enabled():
            results = [match for match in results if match[0] not in {"int_literal", "from_clause"}]
        return results

    def match_int_literal(self, node, parent):
        if isinstance(node, exp.Literal) and node.is_int:
            if self.db_type == "mysql":
                current = node
                while current.parent is not None:
                    ancestor = current.parent
                    if isinstance(ancestor, (exp.Limit, exp.Offset, exp.WindowSpec, exp.DataType)):
                        return None
                    if (
                        isinstance(ancestor, (exp.Lead, exp.Lag, exp.NthValue))
                        and current.arg_key == "offset"
                    ):
                        return None
                    if isinstance(ancestor, exp.Ntile):
                        return None
                    current = ancestor
            if parent is not None and isinstance(parent, exp.WindowSpec):
                print("Skip integer literal in Window")
                return None
            p = parent
            if p is not None and isinstance(p, exp.Ordered):
                return None
            while p is not None:
                if isinstance(p, exp.Order):
                    ancestor = p.parent
                    if ancestor is not None and (
                        isinstance(ancestor, exp.Union)
                        or isinstance(ancestor, exp.Intersect)
                        or isinstance(ancestor, exp.Except)
                    ):
                        return None
                    break
                if isinstance(p, exp.Group):
                    return None
                p = getattr(p, "parent", None)
            return ("int_literal", node, parent, {"value": int(node.this)})
        return None

    def match_from_clause(self, node, parent):
        if not (isinstance(node, exp.From) and isinstance(parent, exp.Select)):
            return None
        while isinstance(parent.parent, exp.Union):
            parent = parent.parent
            if isinstance(parent.parent, exp.CTE):
                return None
        order = parent.args.get("order")
        if order is None:
            return ("from_clause", node, parent, {"outer_order_exprs": []})
        select_exprs = parent.expressions or []
        output_names = set()
        expr_to_alias = {}
        for select_item in select_exprs:
            if isinstance(select_item, exp.Alias):
                alias_name = select_item.alias
                if alias_name:
                    output_names.add(alias_name)
                    expr_to_alias[select_item.this.sql()] = alias_name
            elif isinstance(select_item, exp.Column):
                if select_item.name:
                    output_names.add(select_item.name)
            else:
                pass
        outer_order_exprs = []
        for ordered in order.expressions:
            order_expr = ordered.this if isinstance(ordered, exp.Ordered) else ordered
            if isinstance(order_expr, exp.Literal) and order_expr.is_int:
                new_order_expr = order_expr.copy()
            elif order_expr.sql() in expr_to_alias:
                new_order_expr = exp.column(expr_to_alias[order_expr.sql()])
            elif isinstance(order_expr, exp.Column):
                if order_expr.table:
                    return None
                if order_expr.name in output_names:
                    new_order_expr = exp.column(order_expr.name)
                else:
                    return None
            else:
                return None
            if isinstance(ordered, exp.Ordered):
                new_ordered = ordered.copy()
                new_ordered.set("this", new_order_expr)
                outer_order_exprs.append(new_ordered)
            else:
                outer_order_exprs.append(new_order_expr)
        return ("from_clause", node, parent, {"outer_order_exprs": outer_order_exprs})

    def _collect_logic_scope(self, select: exp.Select):
        scopes = []
        current = select
        depth = 0
        where_clause_parent = True
        while current is not None:
            if isinstance(current, exp.Select):
                if where_clause_parent:
                    scope_info = self._collect_single_select_scope(current)
                    scope_info["depth"] = depth
                    scope_info["is_current_select"] = depth == 0
                    scopes.append(scope_info)
                    depth += 1
                    where_clause_parent = False
            elif isinstance(current, exp.Where):
                where_clause_parent = True
            elif isinstance(current, exp.Limit) or isinstance(current, exp.Offset):
                break
            elif (
                isinstance(current, exp.Anonymous)
                and current.name.upper() in self.built_in_aggregate_functions
            ):
                break
            elif (
                isinstance(current, exp.AggFunc)
                or isinstance(current, exp.Sum)
                or isinstance(current, exp.Avg)
                or isinstance(current, exp.Min)
                or isinstance(current, exp.Max)
                or isinstance(current, exp.GroupConcat)
                or isinstance(current, exp.Median)
            ):
                break
            current = getattr(current, "parent", None)
        return {
            "scopes": scopes,
            "current_scope": scopes[0] if scopes else None,
            "outer_scopes": scopes[1:],
        }

    def match_logic_expr(self, node, parent):
        if not isinstance(node, exp.Select):
            return None
        if node.args.get("where") is not None and isinstance(
            node.args.get("where").this, exp.Match
        ):
            return None
        where_expr = node.args.get("where")
        scope_info = self._collect_logic_scope(node)
        return ("logic_expr", where_expr, node, scope_info)

    def _collect_single_select_scope(self, select: exp.Select):
        table_sources = []
        derived_sources = []
        visible_relation_names = set()
        visible_columns = set()
        select_aliases = set()
        for item in select.expressions or []:
            if isinstance(item, exp.Alias) and isinstance(item.this, exp.Column):
                select_aliases.add(item.alias)
            elif isinstance(item, exp.Column) and (not isinstance(item.this, exp.Star)):
                visible_columns.add(item.name)

        def handle_source(src):
            if src is None:
                return
            if isinstance(src, exp.Table):
                table_name = src.name
                alias = src.alias_or_name
                visible_relation_names.add(alias)
                table_sources.append({"table": table_name, "alias": alias})
            elif isinstance(src, exp.Subquery):
                alias = src.alias
                if alias:
                    visible_relation_names.add(alias)
                output_cols = []
                columns_in_table = []
                inner = src.this
                if isinstance(inner, exp.Select):
                    for e in inner.expressions or []:
                        if isinstance(e, exp.Alias) and isinstance(e.this, exp.Column):
                            output_cols.append(e.alias)
                            visible_columns.add(e.alias)
                        elif isinstance(e, exp.Column) and (not isinstance(e.this, exp.Star)):
                            output_cols.append(e.name)
                            visible_columns.add(e.name)
                        elif isinstance(e, exp.Star):
                            from_clause = inner.args.get("from_") or inner.args.get("from")
                            if from_clause is not None:
                                if isinstance(from_clause.this, exp.Table):
                                    table_name = from_clause.this.name
                                    columns_in_table.append(table_name)
                            for join in inner.args.get("joins") or []:
                                if isinstance(join.this, exp.Table):
                                    table_name = join.this.name
                                    columns_in_table.append(table_name)
                derived_sources.append(
                    {"alias": alias, "columns": output_cols, "columns_in_table": columns_in_table}
                )

        from_clause = select.args.get("from_")
        if from_clause is not None:
            handle_source(from_clause.this)
        for join in select.args.get("joins") or []:
            handle_source(join.this)
        where = select.args.get("where")
        where_columns = []
        return {
            "visible_relation_names": sorted(visible_relation_names),
            "table_sources": table_sources,
            "derived_sources": derived_sources,
            "where_columns": where_columns,
            "select_aliases": sorted(select_aliases),
            "visible_columns": sorted(visible_columns),
        }

    def match_select_without_union(self, node, parent):
        if not isinstance(node, exp.Select):
            return None
        if parent is not None and isinstance(parent, exp.Union):
            return None
        has_compound_operator = False
        compound_operators_exp = {}
        if node.args.get("limit") is not None or node.args.get("order") is not None:
            has_compound_operator = True
            compound_operators_exp["limit"] = node.args.get("limit")
            compound_operators_exp["order"] = node.args.get("order")
            if node.args.get("order") is not None:
                available_columns = set()
                for item in node.expressions or []:
                    if isinstance(item, exp.Alias):
                        available_columns.add(item.alias)
                    if isinstance(item, exp.Column) and (not isinstance(item.this, exp.Star)):
                        available_columns.add(item.name)
                for item in compound_operators_exp["order"].expressions or []:
                    order_expr = item.this if isinstance(item, exp.Ordered) else item
                    if isinstance(order_expr, exp.Column):
                        if order_expr.name not in available_columns:
                            return None
                    else:
                        return None
        return (
            "select_without_union",
            node,
            parent,
            {
                "has_compound_operator": has_compound_operator,
                "compound_operators_exp": compound_operators_exp,
            },
        )

    def match_columns_family(self, node, parent):
        if isinstance(node, exp.Order):
            return self.match_columns_ordered(node, parent)
        elif isinstance(node, exp.Limit) or isinstance(node, exp.Offset):
            return self.match_columns_limit_offset(node, parent)
        elif isinstance(node, exp.Group):
            return self.match_columns_group(node, parent)
        elif isinstance(node, exp.Having):
            return self.match_columns_having(node, parent)
        elif isinstance(node, exp.Select):
            return self.match_columns_select(node, parent)
        else:
            return None

    def match_columns_ordered(self, node, parent):
        if (
            isinstance(parent, exp.Union)
            or isinstance(parent, exp.Intersect)
            or isinstance(parent, exp.Except)
        ):
            return None
        column_list = []
        for ordered in node.expressions:
            order_expr = ordered.this if isinstance(ordered, exp.Ordered) else ordered
            if isinstance(order_expr, exp.Column) and (not isinstance(order_expr.this, exp.Star)):
                column_list.append(order_expr)
        if (
            column_list == []
            and isinstance(parent, exp.Window)
            and (parent.args.get("spec") is not None)
            and (parent.args.get("spec").args.get("kind").upper() == "RANGE")
        ):
            return None
        scope = None
        print(isinstance(parent, exp.Select))
        if isinstance(parent, exp.Window):
            print(isinstance(parent, exp.Window))
            scope = self._collect_logic_scope(parent.parent)
        else:
            scope = self._collect_logic_scope(parent)
        return ("columns_ordered", node, parent, {"columns_order": column_list, "scope": scope})

    def match_columns_limit_offset(self, node, parent):
        if self.db_type == "mysql":
            return None
        limit_offset_expr = node.args.get("expression")
        return ("columns_limit_offset", node, parent, {"limit_offset_expr": limit_offset_expr})

    def match_columns_group(self, node, parent):
        if self.db_type == "mysql":
            return None
        columns_group = []
        for expr in node.expressions:
            if isinstance(expr, exp.Column):
                columns_group.append(expr)
        scope = self._collect_logic_scope(parent)
        return ("columns_group", node, parent, {"columns_group": columns_group, "scope": scope})

    def match_columns_having(self, node, parent):
        expr_having = node.this
        scope = self._collect_logic_scope(parent)
        return ("columns_having", node, parent, {"expr_having": expr_having, "scope": scope})

    def match_columns_select(self, node, parent):
        if self.db_type == "sqlite":
            return None
        if (
            isinstance(parent, exp.Union)
            or isinstance(parent, exp.Intersect)
            or isinstance(parent, exp.Except)
        ) and parent.args.get("order") is not None:
            return None
        columns_select = []
        for expr in node.expressions:
            if not isinstance(expr, exp.Star) and (
                not (isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star))
            ):
                columns_select.append(expr)
        if len(columns_select) == 0:
            return None
        scope = self._collect_logic_scope(node)
        return ("columns_select", node, parent, {"columns_select": columns_select, "scope": scope})

    def match_select_compound_operator(self, node, parent):
        if not isinstance(node, exp.Select):
            return None
        has_compound_operator = False
        compound_operators_exp = {}
        if node.args.get("limit") is not None or node.args.get("order") is not None:
            has_compound_operator = True
            compound_operators_exp["limit"] = node.args.get("limit")
            compound_operators_exp["order"] = node.args.get("order")
        return (
            "select_compound_operator",
            node,
            parent,
            {
                "has_compound_operator": has_compound_operator,
                "compound_operators_exp": compound_operators_exp,
            },
        )


class Strategy(enum.Enum):
    COUNT = enum.auto()
    NUMOPERATION = enum.auto()
    LOGIC_AND = enum.auto()
    LOGIC_OR = enum.auto()
    LOGIC_REDUNDANT = enum.auto()
    Origin = enum.auto()


class Subquery_alias_formatter:
    counter = 0
    db_type = "sqlite"
    cte_counter = 0

    def get_alias():
        alias = f"ssub{Subquery_alias_formatter.counter}"
        Subquery_alias_formatter.counter += 1
        return alias

    def get_current_alias(self):
        return f"ssub{Subquery_alias_formatter.counter - 1}"

    def format_subquery_alias(self, ast: exp.Subquery, is_join=False, is_relation=False):
        if is_join or (self.db_type.lower() == "mysql" and is_relation):
            if ast.alias:
                return ast
            return ast.as_(Subquery_alias_formatter.get_alias(), table=True)
        else:
            return ast

    def format_table_subquery_alias(self, ast: exp.Table):
        return ast.as_(Subquery_alias_formatter.get_alias(), table=True)

    def set_db_type(self, db_type):
        self.db_type = db_type.lower()

    def get_cte_name(self):
        cte_name = f"ccte{Subquery_alias_formatter.cte_counter}"
        Subquery_alias_formatter.cte_counter += 1
        return cte_name

    def clear():
        Subquery_alias_formatter.counter = 0
        Subquery_alias_formatter.cte_counter = 0


def cte_builder(expr, cte_name, db_type="sqlite"):
    MATERIALIZE = random.randint(0, 10)
    cte_exp = exp.CTE(this=expr.copy(), alias=exp.TableAlias(this=exp.to_identifier(cte_name)))
    if db_type.lower() == "mysql":
        return cte_exp
    if MATERIALIZE < 5:
        cte_exp.set("materialized", True)
    elif MATERIALIZE < 6:
        cte_exp.set("materialized", False)
    return cte_exp


class Replacer(ABC):

    def __init__(self, target: Specimen, db_type="sqlite"):
        db_type = db_type.lower()
        self.picked_case = copy.deepcopy(target)
        self.ori_ast = sqlglot.parse_one(self.picked_case.data_retrieve, read=db_type)
        self.db_type = db_type
        self.subquery_alias_formatter = Subquery_alias_formatter()
        self.subquery_alias_formatter.set_db_type(db_type)
        return

    @abstractmethod
    def replacement_builder(self, target_value):
        pass

    def mutate_case_query(self, ast):
        ori_ast_copy = self.ori_ast.copy()
        ast_copy = ast.copy()
        ast_copy_without_order_limit = ast.copy()
        if ast.args.get("with_") is not None:
            ori_ast_copy.set("with_", ast.args.get("with_"))
            ast_copy.set("with_", None)
        if ori_ast_copy.args.get("order") is not None or ast.args.get("order") is not None:
            return ast
        if ast_copy.args.get("limit") is not None:
            return ast
        ori_ast_copy.set("limit", None)
        ori_ast_copy.set("offset", None)
        rand_strategy = random.randint(0, 10)
        if rand_strategy < 5:
            return exp.Intersect(this=ori_ast_copy, expression=ast_copy)
        else:
            if ast_copy_without_order_limit.args.get("limit") is not None:
                ast_copy_without_order_limit.set("limit", None)
            return exp.Union(this=ast_copy_without_order_limit, expression=ast_copy)


class IntLiteralReplacer(Replacer):

    def __init__(self, target: Specimen, db_type="sqlite"):
        super().__init__(target, db_type)
        self.cte_list = []
        self.cte_recursive = False

    def get_cte_list(self):
        return self.cte_list

    def get_cte_recursive(self):
        return self.cte_recursive

    def get_random_strategy(self, lower: int, upper: int):
        random_value = random.randint(lower, upper)
        if random_value < 1:
            return Strategy.COUNT
        else:
            return Strategy.NUMOPERATION

    def replacement_builder(self, target_value, use_cte=False):
        self.use_cte = use_cte
        query = self.picked_case.data_retrieve
        result_lines = self.picked_case.result_lines
        result_types = self.picked_case.result_types
        result_column_names = self.picked_case.column_names
        ori_exp = sqlglot.parse_one(query, read=self.db_type)
        cte_name = None
        if use_cte:
            if self.db_type in {"sqlite", "mysql"} and ori_exp.args.get("with_") is not None:
                self.cte_list.extend(ori_exp.args["with_"].expressions)
                if ori_exp.args["with_"].recursive:
                    self.cte_recursive = True
            if self.db_type in {"sqlite", "mysql"}:
                ori_exp.set("with_", None)
            cte_name = self.subquery_alias_formatter.get_cte_name()
            new_cte_exp = cte_builder(ori_exp, cte_name, self.db_type)
            self.cte_list.insert(0, new_cte_exp)
        from_exp = (
            self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=ori_exp.copy()), is_relation=True
            )
            if not use_cte
            else exp.Table(this=exp.to_identifier(cte_name))
        )
        if self.db_type == "mysql":
            evaluation.note_strategy(Strategy.COUNT)
            return self.replacement_builder_with_count_only(target_value, from_exp, result_lines)
        strategy = self.get_random_strategy(0, 9)
        column_exprs = ori_exp.expressions or []
        if (
            len(column_exprs) == 1
            and isinstance(column_exprs[0], exp.Star)
            or self.picked_case.result_lines > 100
        ):
            strategy = Strategy.COUNT
        evaluation.note_strategy(strategy)
        if strategy == Strategy.COUNT:
            count_subquery = exp.select(exp.Count(this=exp.Star())).from_(from_exp).subquery()
            count_subquery = self.subquery_alias_formatter.format_subquery_alias(count_subquery)
            if (
                target_value > 9223372036854775807
                or target_value < -9223372036854775808
                or abs(target_value - result_lines) > 9223372036854775807
            ):
                return exp.Literal.number(target_value)
            elif result_lines == target_value:
                return count_subquery
            else:
                diff = target_value - result_lines
                if diff == 0:
                    return count_subquery
                if diff > 0:
                    adjusted = exp.Add(this=count_subquery, expression=exp.Literal.number(diff))
                else:
                    adjusted = exp.Sub(this=count_subquery, expression=exp.Literal.number(-diff))
                return exp.Paren(this=adjusted)
        else:
            int_candidates = []
            for row_idx, row_types in enumerate(result_types):
                for col_idx, row_col_type in enumerate(row_types):
                    if row_col_type.lower() in ("int", "integer"):
                        int_candidates.append((row_idx, col_idx))
            if not int_candidates:
                return self.replacement_builder_with_count_only(
                    target_value, from_exp, result_lines
                )
            row_idx, col_idx = random.choice(int_candidates)
            cor_ref = exp.column(result_column_names[col_idx])
            col_name = result_column_names[col_idx]
            first_idx = result_column_names.index(col_name)
            if result_column_names.count(col_name) > 1 and col_idx != first_idx:
                return self.replacement_builder_with_count_only(
                    target_value, from_exp, result_lines
                )
            elif (
                self.picked_case.retrieve_result[row_idx][col_idx] > 9223372036854775807
                or self.picked_case.retrieve_result[row_idx][col_idx] < -9223372036854775808
                or target_value > 9223372036854775807
                or (target_value < -9223372036854775808)
                or (
                    abs(target_value - self.picked_case.retrieve_result[row_idx][col_idx])
                    > 9223372036854775807
                )
            ):
                return exp.Literal.number(target_value)
            use_agg_func = False
            for col in column_exprs:
                if isinstance(col, exp.Alias) and col.alias == col_name:
                    if (
                        isinstance(col.this, exp.Anonymous)
                        and col.this.name.upper() in ASTMatcher.built_in_aggregate_functions
                    ):
                        use_agg_func = True
                    elif isinstance(
                        col.this,
                        (
                            exp.Count,
                            exp.Sum,
                            exp.Avg,
                            exp.Min,
                            exp.Max,
                            exp.GroupConcat,
                            exp.Median,
                        ),
                    ):
                        use_agg_func = True
                    elif isinstance(col.this, exp.Window):
                        use_agg_func = True
                    break
            inner_subquery = from_exp.copy()
            filter_exp = exp.EQ(
                this=cor_ref.copy(),
                expression=exp.Literal.number(self.picked_case.retrieve_result[row_idx][col_idx]),
            )
            if self.picked_case.retrieve_result[row_idx][col_idx] == target_value:
                return self.format_result_replacement(
                    cor_ref, inner_subquery, filter_exp, use_agg_func
                )
            else:
                diff = target_value - self.picked_case.retrieve_result[row_idx][col_idx]
                if diff >= 0:
                    cor_ref = exp.Add(this=cor_ref, expression=exp.Literal.number(diff))
                else:
                    cor_ref = exp.Sub(this=cor_ref, expression=exp.Literal.number(-diff))
                return self.format_result_replacement(
                    cor_ref, inner_subquery, filter_exp, use_agg_func
                )

    def format_result_replacement(self, cor_ref, from_exp, filter_exp, use_agg_func=False):
        inner_select = from_exp.this if isinstance(from_exp.this, exp.Select) else None
        if self.db_type.lower() == "sqlite":
            cor_ref = exp.Case(
                this=cor_ref.copy(),
                ifs=[exp.If(this=exp.Literal.number(1), true=cor_ref.copy())],
                default=cor_ref.copy(),
            )
        return (
            exp.select(cor_ref)
            .from_(from_exp)
            .where(exp.Where(this=filter_exp))
            .limit(1)
            .subquery()
        )

    def replacement_builder_with_count_only(self, target_value: int, from_exp, result_lines: int):
        count_subquery = self.subquery_alias_formatter.format_subquery_alias(
            exp.select(exp.Count(this=exp.Star())).from_(from_exp).subquery()
        )
        if self.db_type == "mysql":
            count_subquery = exp.Cast(
                this=count_subquery, to=exp.DataType.build("SIGNED", dialect="mysql")
            )
        if (
            target_value > 9223372036854775807
            or target_value < -9223372036854775808
            or abs(target_value - result_lines) > 9223372036854775807
        ):
            return exp.Literal.number(target_value)
        diff = target_value - result_lines
        if diff == 0:
            return count_subquery
        if diff > 0:
            expr = exp.Add(this=count_subquery, expression=exp.Literal.number(diff))
        else:
            expr = exp.Sub(this=count_subquery, expression=exp.Literal.number(-diff))
        return exp.Paren(this=expr)


class LogicReplacer(Replacer):

    def __init__(self, target: Specimen, db_type="sqlite", table_columns_map: dict = None):
        super().__init__(target, db_type)
        self.cte_list = []
        self.cte_recursive = False
        self.cte_name = None
        self.from_exp = None
        self.sql_info = None
        self.has_sql_info = False
        self.table_columns_map = table_columns_map or {}
        self.avaliable_columns = []

    def set_sql_info(self, sql_info):
        self.sql_info = sql_info
        self.has_sql_info = True
        self.avaliable_columns = []
        for sql_info_item in sql_info:
            if (
                self.db_type == "sqlite"
                and sql_info_item["select_aliases"]
                and sql_info_item["is_current_select"]
            ):
                self.avaliable_columns.extend(
                    [
                        col
                        for col in sql_info_item["select_aliases"]
                        if col not in self.avaliable_columns
                    ]
                )
            if sql_info_item["table_sources"]:
                for table_source in sql_info_item["table_sources"]:
                    try:
                        table_name = table_source["table"]
                        print(table_source)
                        print(sql_info_item)
                    except KeyError:
                        print(table_source)
                        print(sql_info_item)
                    if table_name in self.table_columns_map:
                        columns = self.table_columns_map[table_name]
                        for col in columns:
                            if table_source["alias"]:
                                col_with_alias = f"{table_source['alias']}.{col}"
                                if col_with_alias not in self.avaliable_columns:
                                    self.avaliable_columns.append(col_with_alias)
                            else:
                                col_with_alias = f"{table_name}.{col}"
                                if col_with_alias not in self.avaliable_columns:
                                    self.avaliable_columns.append(col_with_alias)
            if sql_info_item["derived_sources"]:
                for derived_source in sql_info_item["derived_sources"]:
                    if derived_source["alias"]:
                        for col in derived_source["columns"]:
                            col_with_alias = f"{derived_source['alias']}.{col}"
                            if col_with_alias not in self.avaliable_columns:
                                self.avaliable_columns.append(col_with_alias)
                    for table in derived_source["columns_in_table"]:
                        if table in self.table_columns_map:
                            columns = self.table_columns_map[table]
                            if derived_source["alias"]:
                                for col in columns:
                                    col_with_alias = f"{derived_source['alias']}.{col}"
                                    if col_with_alias not in self.avaliable_columns:
                                        self.avaliable_columns.append(col_with_alias)

    def get_random_column(self):
        if self.avaliable_columns:
            column_name = random.choice(self.avaliable_columns)
            table_name = None
            if "." in column_name:
                table_name, column_name = column_name.split(".", 1)
            return exp.column(column_name, table=table_name)
        else:
            return exp.Literal.number(0)

    def _random_logic(self, depth, max_depth):
        left = self.get_random_exp(depth + 1, max_depth)
        right = self.get_random_exp(depth + 1, max_depth)
        if random.random() < 0.4:
            return exp.And(this=left, expression=right)
        elif random.random() < 0.8:
            return exp.Or(this=left, expression=right)
        else:
            target = self.get_random_exp(depth + 1, max_depth)
            return exp.paren(
                exp.Between(this=exp.paren(target), low=exp.paren(left), high=exp.paren(right))
            )

    def _random_compare(self, depth, max_depth):
        left = self.get_random_exp(depth + 1, max_depth)
        right = self.get_random_exp(depth + 1, max_depth)
        ops = [
            lambda a, b: exp.EQ(this=a, expression=b),
            lambda a, b: exp.NEQ(this=a, expression=b),
            lambda a, b: exp.GT(this=a, expression=b),
            lambda a, b: exp.GTE(this=a, expression=b),
            lambda a, b: exp.LT(this=a, expression=b),
            lambda a, b: exp.LTE(this=a, expression=b),
            lambda a, b: exp.Is(this=a, expression=b),
        ]
        ops_db_specific = []
        if self.db_type.lower() == "sqlite":
            ops_db_specific.append(lambda a, b: exp.Like(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.ILike(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.NotLike(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.NotILike(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.NullSafeEQ(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.NotNullSafeEQ(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.RegExp(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.NotRegExp(this=a, expression=b))
        return random.choice(ops)(left, right)

    def _random_binary(self, depth, max_depth):
        left = self.get_random_exp(depth + 1, max_depth)
        right = self.get_random_exp(depth + 1, max_depth)
        ops = [
            lambda a, b: exp.Add(this=a, expression=b),
            lambda a, b: exp.Sub(this=a, expression=b),
            lambda a, b: exp.Mul(this=a, expression=b),
            lambda a, b: exp.Div(this=a, expression=b),
            lambda a, b: exp.Mod(this=a, expression=b),
            lambda a, b: exp.BitwiseAnd(this=a, expression=b),
            lambda a, b: exp.BitwiseOr(this=a, expression=b),
        ]
        ops_db_specific = []
        if self.db_type.lower() == "sqlite":
            ops_db_specific.append(lambda a, b: exp.JSONExtractScalar(this=a, expression=b))
            ops_db_specific.append(lambda a, b: exp.JSONExtract(this=a, expression=b))
        return random.choice(ops)(left, right)

    def _random_unary(self, depth, max_depth):
        expr = self.get_random_exp(depth + 1, max_depth)
        ops = [
            lambda x: exp.Mul(this=exp.Literal.number(-1), expression=x),
            lambda x: exp.Not(this=x),
            lambda x: exp.Paren(this=x),
        ]
        return random.choice(ops)(expr)

    def _random_leaf(self):
        if self.avaliable_columns and random.random() < 0.6:
            return self.get_random_column()
        r = random.random()
        if r < 0.4:
            return exp.Literal.number(randInt())
        elif r < 0.7:
            return exp.Literal.string(randString())
        elif r < 0.9:
            return exp.Literal.number(randFloat())
        else:
            return exp.null()

    def get_random_exp(self, depth=0, max_depth=3):
        if self.db_type == "mysql":
            if depth >= max_depth or random.random() < 0.5:
                return exp.Is(this=self.get_random_column(), expression=exp.Null())
            left = self.get_random_exp(depth + 1, max_depth)
            if random.random() < 0.3:
                return exp.Not(this=exp.Paren(this=left))
            right = self.get_random_exp(depth + 1, max_depth)
            op = random.choice((exp.And, exp.Or))
            return exp.Paren(this=op(this=left, expression=right))
        if depth >= max_depth:
            return self._random_leaf()
        p = random.random()
        if p < 0.35:
            return self._random_leaf()
        if p < 0.5:
            return self._random_unary(depth, max_depth)
        if p < 0.7:
            return self._random_binary(depth, max_depth)
        if p < 0.9:
            return self._random_compare(depth, max_depth)
        return self._random_logic(depth, max_depth)

    def get_cte_list(self):
        return self.cte_list

    def get_cte_recursive(self):
        return self.cte_recursive

    def get_random_strategy(self):
        random_value = random.randint(0, 10)
        if random_value < 3:
            return Strategy.LOGIC_AND
        elif random_value < 6:
            return Strategy.LOGIC_OR
        else:
            return Strategy.LOGIC_REDUNDANT

    def get_random_true_expression(self):
        ran = random.random()
        picked_query = self.picked_case.data_retrieve
        picked_ast = sqlglot.parse_one(sql=picked_query, read=self.db_type)
        column_num = self.picked_case.result_columns
        result_row_num = self.picked_case.result_lines
        if ran < 0.25 and len(self.avaliable_columns) == 0:
            if result_row_num == 0:
                result = exp.select(
                    exp.EQ(this=exp.Count(this=exp.Star()), expression=exp.Literal.number(0))
                ).from_(self.from_exp.copy())
            else:
                result = exp.select(exp.Count(this=exp.Star())).from_(self.from_exp.copy())
        elif ran < 0.5 and len(self.avaliable_columns) == 0:
            if result_row_num == 0:
                result = exp.Not(
                    this=exp.Exists(
                        this=(
                            picked_ast.copy()
                            if not self.use_cte
                            else exp.select(exp.Star()).from_(
                                exp.Table(this=exp.to_identifier(self.cte_name))
                            )
                        )
                    )
                )
            else:
                result = exp.Exists(
                    this=(
                        picked_ast.copy()
                        if not self.use_cte
                        else exp.select(exp.Star()).from_(
                            exp.Table(this=exp.to_identifier(self.cte_name))
                        )
                    )
                )
        else:
            rand_exp = exp.paren(self.get_random_exp())
            true_exp = exp.Or(
                this=exp.Or(this=rand_exp.copy(), expression=exp.Not(this=rand_exp.copy())),
                expression=exp.Is(this=rand_exp.copy(), expression=exp.null()),
            )
            result = exp.paren(true_exp)
        return result

    def get_random_false_expression(self):
        ran = random.random()
        picked_query = self.picked_case.data_retrieve
        picked_ast = sqlglot.parse_one(sql=picked_query, read=self.db_type)
        column_num = self.picked_case.result_columns
        result_row_num = self.picked_case.result_lines
        if ran < 0.25 and len(self.avaliable_columns) == 0:
            if result_row_num == 0:
                result = exp.select(
                    exp.NEQ(this=exp.Count(this=exp.Star()), expression=exp.Literal.number(0))
                ).from_(self.from_exp.copy())
            else:
                result = exp.select(
                    exp.LTE(this=exp.Count(this=exp.Star()), expression=exp.Literal.number(0))
                ).from_(self.from_exp.copy())
        elif ran < 0.5 and len(self.avaliable_columns) == 0:
            if result_row_num == 0:
                result = exp.Exists(
                    this=(
                        picked_ast.copy()
                        if not self.use_cte
                        else exp.select(exp.Star()).from_(
                            exp.Table(this=exp.to_identifier(self.cte_name))
                        )
                    )
                )
            else:
                result = exp.Not(
                    this=exp.Exists(
                        this=(
                            picked_ast.copy()
                            if not self.use_cte
                            else exp.select(exp.Star()).from_(
                                exp.Table(this=exp.to_identifier(self.cte_name))
                            )
                        )
                    )
                )
        else:
            rand_exp = exp.paren(self.get_random_exp())
            false_exp = exp.And(
                this=exp.And(this=rand_exp.copy(), expression=exp.Not(this=rand_exp.copy())),
                expression=exp.Not(this=exp.Is(this=rand_exp.copy(), expression=exp.null())),
            )
            result = exp.paren(false_exp)
        return result

    def mutate_picked_case(self):
        pass

    def case_when_builder(self, target_exp):
        if self.db_type == "mysql":
            condition = self.get_random_true_expression()
            if isinstance(condition, exp.Select):
                condition = exp.Subquery(this=condition)
            return exp.Case(
                ifs=[exp.If(this=condition, true=target_exp.copy())], default=target_exp.copy()
            )
        picked_query = self.picked_case.data_retrieve
        picked_ast = sqlglot.parse_one(sql=picked_query, read=self.db_type)
        true_exp = self.get_random_true_expression()
        false_exp = self.get_random_false_expression()
        if isinstance(true_exp, exp.Select):
            true_exp = self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=true_exp)
            )
        if isinstance(false_exp, exp.Select):
            false_exp = self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=false_exp)
            )
        randNum = random.randint(0, 100)
        case_exp = None
        if randNum <= 25:
            exist_select = self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(
                    this=exp.select(
                        exp.Exists(
                            this=(
                                picked_ast.copy()
                                if not self.use_cte
                                else exp.select(exp.Star()).from_(
                                    exp.Table(this=exp.to_identifier(self.cte_name))
                                )
                            )
                        )
                    )
                )
            )
            case_exp = exp.Case(
                this=exist_select,
                ifs=[
                    exp.If(this=exp.Literal.number(1), true=target_exp.copy()),
                    exp.If(this=exp.Literal.number(0), true=target_exp.copy()),
                ],
                default=self.get_random_exp(),
            )
        elif randNum <= 50:
            case_exp = exp.Case(
                ifs=[exp.If(this=true_exp, true=target_exp.copy())], default=self.get_random_exp()
            )
        elif randNum <= 75:
            case_exp = exp.Case(
                ifs=[exp.If(this=false_exp, true=self.get_random_exp())], default=target_exp.copy()
            )
        else:
            exist_select = exp.Subquery(
                this=exp.select(
                    exp.Exists(
                        this=(
                            picked_ast.copy()
                            if not self.use_cte
                            else exp.select(exp.Star()).from_(
                                exp.Table(this=exp.to_identifier(self.cte_name))
                            )
                        )
                    )
                )
            )
            case_exp = exp.Case(
                ifs=[
                    exp.If(this=exist_select.copy(), true=target_exp.copy()),
                    exp.If(this=exp.Not(this=exist_select.copy()), true=target_exp.copy()),
                ],
                default=self.get_random_exp(),
            )
        return case_exp

    def replacement_builder(self, target_value=None, strategy=Strategy.LOGIC_AND, use_cte=False):
        evaluation.note_strategy(strategy)
        evaluation.note_bindings(self)
        if not evaluation.composition_enabled():
            return evaluation.local_replacement(self, target_value, strategy)
        self.use_cte = use_cte
        picked_query = self.picked_case.data_retrieve
        picked_ast = sqlglot.parse_one(sql=picked_query, read=self.db_type)
        if self.use_cte:
            if self.db_type in {"sqlite", "mysql"} and picked_ast.args.get("with_") is not None:
                self.cte_list.extend(picked_ast.args["with_"].expressions)
                if picked_ast.args["with_"].recursive:
                    self.cte_recursive = True
            if self.db_type in {"sqlite", "mysql"}:
                picked_ast.set("with_", None)
            cte_name = self.subquery_alias_formatter.get_cte_name()
            new_cte_exp = cte_builder(picked_ast, cte_name, self.db_type)
            self.cte_name = cte_name
            self.cte_list.insert(0, new_cte_exp)
        self.from_exp = (
            self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=picked_ast.copy()), is_relation=True
            )
            if not self.use_cte
            else exp.Table(this=exp.to_identifier(self.cte_name))
        )
        if strategy == Strategy.LOGIC_AND:
            expr = self.get_random_true_expression()
            if isinstance(expr, exp.Select) and target_value is not None:
                return exp.And(
                    this=target_value.copy(),
                    expression=self.subquery_alias_formatter.format_subquery_alias(
                        exp.Subquery(this=expr)
                    ),
                )
            elif isinstance(expr, exp.Select) and target_value is None:
                return self.subquery_alias_formatter.format_subquery_alias(exp.Subquery(this=expr))
            elif target_value is not None:
                return exp.And(this=target_value.copy(), expression=expr)
            else:
                return expr
        elif strategy == Strategy.LOGIC_OR:
            expr = self.get_random_false_expression()
            if isinstance(expr, exp.Select) and target_value is not None:
                return exp.Or(
                    this=target_value.copy(),
                    expression=self.subquery_alias_formatter.format_subquery_alias(
                        exp.Subquery(this=expr)
                    ),
                )
            elif isinstance(expr, exp.Select) and target_value is None:
                return self.subquery_alias_formatter.format_subquery_alias(exp.Subquery(this=expr))
            elif target_value is not None:
                return exp.Or(this=target_value.copy(), expression=expr)
            else:
                return expr
        elif strategy == Strategy.LOGIC_REDUNDANT:
            expr = self.case_when_builder(target_value.copy())
            return expr
        return None


class FromClauseReplacer(Replacer):

    def __init__(self, target: Specimen, db_type="sqlite"):
        super().__init__(target, db_type)
        self.cte_list = []
        self.cte_recursive = False

    def get_cte_list(self):
        return self.cte_list

    def get_cte_recursive(self):
        return self.cte_recursive

    def get_random_strategy(self, lower: int, upper: int):
        random_value = random.randint(lower, upper)
        if random_value < 2:
            return Strategy.COUNT
        else:
            return Strategy.Origin

    def replacement_builder(self, use_cte=False, join_type="left"):
        self.use_cte = use_cte
        query = self.picked_case.data_retrieve
        result_lines = self.picked_case.result_lines
        ori_exp = sqlglot.parse_one(query, read=self.db_type)
        cte_name = None
        if use_cte:
            if self.db_type in {"sqlite", "mysql"} and ori_exp.args.get("with_") is not None:
                self.cte_list.extend(ori_exp.args["with_"].expressions)
                if ori_exp.args["with_"].recursive:
                    self.cte_recursive = True
            if self.db_type in {"sqlite", "mysql"}:
                ori_exp.set("with_", None)
            cte_name = self.subquery_alias_formatter.get_cte_name()
            new_cte_exp = cte_builder(ori_exp, cte_name, self.db_type)
            self.cte_list.insert(0, new_cte_exp)
        from_exp = (
            self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=ori_exp.copy()), is_relation=True
            )
            if not use_cte
            else exp.Table(this=exp.to_identifier(cte_name))
        )
        strategy = self.get_random_strategy(0, 9)
        if strategy == Strategy.COUNT:
            count_subquery = exp.select(exp.Count(this=exp.Star())).from_(from_exp).subquery()
            count_subquery = self.subquery_alias_formatter.format_subquery_alias(count_subquery)
            return count_subquery
        else:
            cor_ref = exp.Star()
            if join_type.lower() == "left" or join_type.lower() == "right":
                if result_lines > 1:
                    return exp.select(cor_ref).from_(from_exp).limit(1).subquery()
                else:
                    return from_exp
            elif result_lines != 1:
                return exp.select(exp.Count(this=exp.Star())).from_(from_exp).subquery()
            else:
                return from_exp

    def get_random_join_type(self):
        join_types = ["left", "right", "inner", "cross"]
        return random.choice(join_types)


class CompoundReplacer(Replacer):

    def __init__(self, target: Specimen, db_type="sqlite"):
        super().__init__(target, db_type)

    def get_cte_list(self):
        return None

    def replacement_builder(self, target_value):
        pass


class SQLASTError(ValueError):
    pass


def validate_transform_ast(ast, context="transform"):
    if not isinstance(ast, exp.Expression):
        raise SQLASTError(f"{context}: root must be Expression, got {type(ast).__name__}")
    stack = [(ast, type(ast).__name__)]
    seen = set()
    while stack:
        node, path = stack.pop()
        if id(node) in seen:
            raise SQLASTError(
                f"{context}: {path} reuses an AST node; use .copy() for each occurrence"
            )
        seen.add(id(node))
        if isinstance(node, exp.Case):
            branches = node.args.get("ifs")
            if not isinstance(branches, list) or not branches:
                raise SQLASTError(f"{context}: {path}.ifs must be a nonempty list of exp.If")
            for index, branch in enumerate(branches):
                if not isinstance(branch, exp.If):
                    raise SQLASTError(
                        f"{context}: {path}.ifs[{index}] must be exp.If, got {type(branch).__name__}"
                    )
                for key in ("this", "true"):
                    if not isinstance(branch.args.get(key), exp.Expression):
                        raise SQLASTError(
                            f"{context}: {path}.ifs[{index}].{key} must be Expression"
                        )
        identifier_fields = []
        if isinstance(node, exp.Alias):
            identifier_fields.append("alias")
        if isinstance(node, exp.TableAlias):
            identifier_fields.append("this")
        if isinstance(node, exp.Column):
            identifier_fields.extend(
                (key for key in ("table", "db", "catalog") if node.args.get(key) is not None)
            )
        for key in identifier_fields:
            if not isinstance(node.args.get(key), exp.Identifier):
                raise SQLASTError(
                    f"{context}: {path}.{key} must be Identifier, got {type(node.args.get(key)).__name__}"
                )
        if isinstance(node, (exp.Table, exp.Subquery, exp.CTE)):
            alias = node.args.get("alias")
            if alias is not None and (not isinstance(alias, (exp.TableAlias, exp.Identifier))):
                raise SQLASTError(
                    f"{context}: {path}.alias must be TableAlias/Identifier, got {type(alias).__name__}"
                )
        if isinstance(node, exp.Subquery) and (not isinstance(node.this, (exp.Query, exp.Table))):
            raise SQLASTError(
                f"{context}: {path}.this must be a query/table; use exp.Paren for scalar arithmetic"
            )
        for key, value in node.args.items():
            items = enumerate(value) if isinstance(value, list) else [(None, value)]
            for index, child in items:
                child_path = f"{path}.{key}" + (f"[{index}]" if index is not None else "")
                if isinstance(child, exp.Expression):
                    stack.append((child, child_path))
                elif isinstance(child, (tuple, list, dict)):
                    raise SQLASTError(
                        f"{context}: {child_path} contains {type(child).__name__}, expected an AST node"
                    )


class QueryTransformer:

    def __init__(
        self,
        matcher: ASTMatcher,
        replacers: dict,
        replace_prob=0.3,
        max_iters=1,
        table_columns_map: dict = None,
        db_type="sqlite",
    ):
        db_type = db_type.lower()
        if getattr(matcher, "db_type", db_type) != db_type:
            raise ValueError(f"Matcher dialect differs from {db_type}; use build_matcher(db_type)")
        for name, replacer in replacers.items():
            if getattr(replacer, "db_type", db_type) != db_type:
                raise ValueError(
                    f"Replacer {name!r} dialect differs from {db_type}; pass db_type to its constructor"
                )
        self.matcher = matcher
        self.replacers = replacers
        self.db_type = db_type
        self.replace_prob = replace_prob
        self.max_iters = max_iters
        self.table_columns_map = table_columns_map
        self.use_cte = False
        self.last_mutation = None
        self.subquery_alias_formatter = Subquery_alias_formatter()
        self.subquery_alias_formatter.set_db_type(db_type)

    def maybe_replace(self, match):
        mtype, node, parent, info = match
        replace_root_select = False
        if mtype not in self.replacers:
            replacer = self.replacers["other"]
        else:
            replacer = self.replacers[mtype]
        if mtype == "int_literal":
            replacement = replacer.replacement_builder(
                target_value=info["value"], use_cte=self.use_cte
            )
            node.replace(replacement)
        elif mtype == "from_clause":
            parent_select_with_alias = self.subquery_alias_formatter.format_subquery_alias(
                exp.Subquery(this=parent.copy()), is_join=True
            )
            parent_alias = parent_select_with_alias.alias
            join_type = replacer.get_random_join_type()
            replacement = replacer.replacement_builder(use_cte=self.use_cte, join_type=join_type)
            if self.db_type == "mysql" and isinstance(replacement, exp.Subquery):
                replacement = self.subquery_alias_formatter.format_subquery_alias(
                    replacement, is_relation=True
                )
            new_select = None
            if join_type.lower() == "left":
                new_select = (
                    exp.select(exp.Column(this=exp.Star(), table=exp.to_identifier(parent_alias)))
                    .from_(parent_select_with_alias)
                    .join(replacement, join_type="left")
                )
            elif join_type.lower() == "right":
                new_select = (
                    exp.select(exp.Column(this=exp.Star(), table=exp.to_identifier(parent_alias)))
                    .from_(replacement)
                    .join(parent_select_with_alias, join_type="right")
                )
            elif join_type.lower() == "inner":
                new_select = (
                    exp.select(exp.Column(this=exp.Star(), table=exp.to_identifier(parent_alias)))
                    .from_(parent_select_with_alias)
                    .join(replacement, join_type="inner")
                )
            elif join_type.lower() == "cross":
                new_select = (
                    exp.select(exp.Column(this=exp.Star(), table=exp.to_identifier(parent_alias)))
                    .from_(parent_select_with_alias)
                    .join(replacement, join_type="cross")
                )
            if self.db_type == "mysql" and join_type.lower() in {"left", "right"}:
                new_select.args["joins"][-1].set("on", exp.true())
            if info["outer_order_exprs"]:
                new_select.set(
                    "order", exp.Order(expressions=[e.copy() for e in info["outer_order_exprs"]])
                )
            if parent.parent is None:
                replacement = new_select
                replace_root_select = True
            else:
                parent.replace(new_select)
        elif mtype == "logic_expr":
            replacer.set_sql_info(info["scopes"])
            if node is None:
                replacement = replacer.replacement_builder(target_value=node, use_cte=self.use_cte)
                new_where_condition = exp.Where(this=replacement)
                parent.set("where", new_where_condition)
            else:
                strategy = replacer.get_random_strategy()
                evaluation.note_strategy(strategy)
                replacement = replacer.replacement_builder(
                    target_value=node.this, strategy=strategy, use_cte=self.use_cte
                )
                new_where_condition = exp.Where(this=replacement)
                node.replace(new_where_condition)
        elif mtype == "select_without_union":
            first_select = node.copy()
            second_select = node.copy()
            has_compound_operator = info["has_compound_operator"]
            compound_operators_exp = info["compound_operators_exp"]
            if compound_operators_exp.get("limit") and compound_operators_exp["limit"] is not None:
                first_select.set("limit", None)
            if compound_operators_exp.get("order") and compound_operators_exp["order"] is not None:
                first_select.set("order", None)
            if second_select.args.get("with_"):
                second_select.set("with_", None)
            replacement = exp.intersect(first_select, second_select)
            if parent is None:
                replace_root_select = True
            else:
                node.replace(replacement)
        elif mtype == "columns_ordered":
            columns_list = info["columns_order"]
            if isinstance(parent, exp.Window):
                replacer.set_sql_info(info["scope"]["outer_scopes"])
            else:
                replacer.set_sql_info(info["scope"]["scopes"])
            is_add_column = random.random() < 0.5
            if len(columns_list) > 0 and (
                is_add_column
                or (
                    isinstance(parent, exp.Window)
                    and parent.args.get("spec") is not None
                    and (parent.args.get("spec").args.get("kind").upper() == "RANGE")
                )
            ):
                random_selected_column = random.choice(columns_list)
                strategy = Strategy.LOGIC_REDUNDANT
                replacement = replacer.replacement_builder(
                    target_value=random_selected_column, strategy=strategy
                )
                random_selected_column.replace(replacement)
            else:
                replacement = replacer.replacement_builder(target_value=None)
                random_index = random.randint(0, len(node.expressions))
                before_ordered_list = node.expressions[0:random_index]
                after_ordered_list = node.expressions[random_index:]
                node.set("expressions", before_ordered_list + [replacement] + after_ordered_list)
        elif mtype == "columns_limit_offset":
            limit_offset_expr = info["limit_offset_expr"]
            strategy = Strategy.LOGIC_REDUNDANT
            replacement = replacer.replacement_builder(
                target_value=limit_offset_expr, strategy=strategy
            )
            limit_offset_expr.replace(replacement)
        elif mtype == "columns_group":
            columns_list = info["columns_group"]
            replacer.set_sql_info(info["scope"]["scopes"])
            is_add_column = random.random() < 0.5
            if is_add_column and len(columns_list) > 0:
                random_selected_column = random.choice(columns_list)
                strategy = Strategy.LOGIC_REDUNDANT
                replacement = replacer.replacement_builder(
                    target_value=random_selected_column, strategy=strategy
                )
                random_selected_column.replace(replacement)
            else:
                replacement = replacer.replacement_builder(target_value=None)
                random_index = random.randint(0, len(node.expressions))
                node.set(
                    "expressions",
                    node.expressions[0:random_index]
                    + [replacement]
                    + node.expressions[random_index:],
                )
        elif mtype == "columns_having":
            having_expr = info["expr_having"]
            replacer.set_sql_info(info["scope"]["scopes"])
            strategy = Strategy.LOGIC_REDUNDANT
            replacement = replacer.replacement_builder(target_value=having_expr, strategy=strategy)
            having_expr.replace(replacement)
        elif mtype == "columns_select":
            columns_list = info["columns_select"]
            replacer.set_sql_info(info["scope"]["outer_scopes"])
            strategy = Strategy.LOGIC_REDUNDANT
            random_selected_column = random.choice(columns_list)
            if isinstance(random_selected_column, exp.Alias):
                target_value = random_selected_column.this
                alias = random_selected_column.args["alias"].copy()
                replacement = replacer.replacement_builder(
                    target_value=target_value, strategy=strategy
                )
                new_alias = exp.Alias(this=replacement, alias=alias)
                random_selected_column.replace(new_alias)
            else:
                replacement = replacer.replacement_builder(
                    target_value=random_selected_column, strategy=strategy
                )
                if isinstance(random_selected_column, exp.Column):
                    new_alias = exp.Alias(
                        this=replacement, alias=random_selected_column.this.copy()
                    )
                    random_selected_column.replace(new_alias)
                else:
                    random_selected_column.replace(replacement)
        if self.use_cte and replacer.get_cte_list():
            cte_list = replacer.get_cte_list()
            cte_recursive = replacer.get_cte_recursive()
            return (replacement, cte_list, cte_recursive, replace_root_select)
        return (replacement, None, False, replace_root_select)

    def transform(self, sql):
        if isinstance(sql, exp.Expression):
            validate_transform_ast(sql, context="input")
        ast = (
            sql.copy()
            if isinstance(sql, exp.Expression)
            else sqlglot.parse_one(sql, read=self.db_type)
        )
        if not isinstance(ast, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            return ast
        self.use_cte = random.random() < 0.5
        self.last_mutation = None
        for _ in range(self.max_iters):
            if random.random() > self.replace_prob:
                continue
            cte_list = None
            cte_recursive = False
            if (
                isinstance(ast, exp.Select)
                and ast.args.get("distinct") == exp.Distinct()
                and (ast.args.get("limit") is None)
                and (ast.args.get("offset") is None)
                and (ast.args.get("order") is None)
                and (random.random() < 0.2)
            ):
                self.last_mutation = "distinct_to_set_operation"
                evaluation.note_action(self.last_mutation, ast)
                inner = ast.copy()
                inner.set("distinct", None)
                with_clause = inner.args.get("with_")
                if with_clause is not None:
                    cte_list = with_clause.expressions
                    cte_recursive = with_clause.recursive
                    inner.set("with_", None)
                if self.db_type == "mysql" or random.random() < 0.5:
                    ast = exp.union(inner, inner.copy())
                    evaluation.note_strategy("UNION")
                else:
                    ast = exp.intersect(inner, inner.copy())
                    evaluation.note_strategy("INTERSECT")
            else:
                matches = self.matcher.find_matches(ast)
                if not matches:
                    continue
                match = random.choice(matches)
                self.last_mutation = match[0]
                evaluation.note_action(self.last_mutation, match[1], self.use_cte)
                replacement, cte_list, cte_recursive, replace_root = self.maybe_replace(match)
                if replace_root:
                    ast = replacement
            evaluation.note_ctes(cte_list)
            merge_transform_ctes(ast, cte_list, cte_recursive, db_type=self.db_type)
            validate_transform_ast(ast, context=f"after {self.last_mutation}")
        return ast


class PrefixGenerator:

    def __init__(self):
        self.counter = 0

    def next(self):
        prefix = f"d{self.counter}"
        self.counter += 1
        return prefix


def specimen_preprocess(
    specimen: Specimen, connection: Sqlite3Connection, table_alias: str, db_type="sqlite"
):
    data_modify_sqls = specimen.data_modify
    for data_modify_sql in data_modify_sqls:
        _execute_statement(connection, data_modify_sql.strip() + f" -- {table_alias}", db_type)
    _commit_specimen(connection, db_type)
    ori_retrieve_sql = specimen.data_retrieve
    ori_tree = sqlglot.parse_one(ori_retrieve_sql, read=db_type)
    for node in ori_tree.walk():
        if isinstance(node, exp.Table):
            table_name = node.this
            node.set("db", exp.to_identifier(table_alias))
            if node.alias == "":
                node.set("alias", exp.TableAlias(this=table_name.copy()))
    specimen.data_retrieve = ori_tree.sql(dialect=db_type)


def build_matcher(db_type="sqlite"):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_rules import components

        return components(globals()).matcher()
    matcher = ASTMatcher(db_type=db_type)
    matcher.register_matcher(matcher.match_int_literal)
    matcher.register_matcher(matcher.match_logic_expr)
    matcher.register_matcher(matcher.match_columns_family)
    return matcher


class SQLExecutionError(RuntimeError):

    def __init__(self, message, *, sql=None, error_number=None):
        super().__init__(message)
        self.sql = sql
        self.error_number = error_number


class MySQLConnectionLost(SQLExecutionError):

    def __init__(self, sql, error_type, error_number, message):
        self.sql = sql
        self.error_type = error_type
        self.error_number = error_number
        self.original_message = message
        super().__init__(
            f"MySQL session lost: {error_type}({error_number}): {message}; SQL: {sql}",
            sql=sql,
            error_number=error_number,
        )


def _mysql_error_number(result=None, error=None):
    result = result if isinstance(result, dict) else {}
    message = str(error) if error is not None else str(result.get("error", ""))
    error_number = result.get("error_code", result.get("errno"))
    if error is not None and error.args and isinstance(error.args[0], int):
        error_number = error.args[0]
    if error_number is None:
        match = re.match("^\\s*\\((\\d+)\\s*,", message)
        if match:
            error_number = int(match.group(1))
    elif isinstance(error_number, str) and error_number.isdigit():
        error_number = int(error_number)
    return error_number


def _mysql_connection_failure(connection, sql, result=None, error=None):
    result = result if isinstance(result, dict) else {}
    error_type = type(error).__name__ if error is not None else result.get("error_type", "")
    message = str(error) if error is not None else str(result.get("error", ""))
    error_number = _mysql_error_number(result=result, error=error)
    raw = getattr(connection, "conn", connection)
    closed = connection is not None and (raw is None or getattr(raw, "open", True) is False)
    fatal_codes = {1053, 2002, 2003, 2006, 2013, 2014, 2055, 4031}
    fatal_types = {
        "InterfaceError",
        "TimeoutError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "ConnectionRefusedError",
        "BrokenPipeError",
    }
    if closed or error_number in fatal_codes or error_type in fatal_types:
        return MySQLConnectionLost(
            sql, error_type or "ClosedConnection", error_number, message or "connection is closed"
        )
    return None


def _mysql_call(connection, sql, execute):
    try:
        result = execute(sql)
    except Exception as error:
        failure = _mysql_connection_failure(connection, sql, error=error)
        if failure is not None:
            raise failure from error
        raise
    failure = _mysql_connection_failure(connection, sql, result=result)
    if failure is not None:
        raise failure
    return result


def _commit_specimen(connection, db_type):
    if db_type != "mysql":
        connection.commit()
        return
    try:
        _mysql_call(connection, "COMMIT", lambda _: connection.commit())
    except MySQLConnectionLost:
        raise
    except Exception as error:
        raise SQLExecutionError(f"MySQL COMMIT failed: {error}") from error


def _execute_statement(connection, sql, db_type="sqlite"):
    if db_type == "mysql":
        return _mysql_call(connection, sql, connection.execute_query)
    return connection.execute_query_without_timeout(sql)


def _query_rows(connection, sql, db_type="sqlite"):
    try:
        if db_type == "mysql":
            result = _mysql_call(connection, sql, connection.execute_query)
        else:
            result = connection.execute_query(sql)
    except MySQLConnectionLost:
        raise
    except SQLExecutionError:
        raise
    except Exception as error:
        if db_type != "mysql":
            raise
        errno = _mysql_error_number(error=error)
        if errno is None:
            raise
        raise SQLExecutionError(f"{sql}: {error}", sql=sql, error_number=errno) from error
    if isinstance(result, dict):
        if result.get("status") != "ok":
            errno = _mysql_error_number(result=result) if db_type == "mysql" else None
            raise SQLExecutionError(
                f"{sql}: {result.get('error', result.get('status'))}", sql=sql, error_number=errno
            )
        return list(result.get("result") or [])
    if result == "bad query":
        raise SQLExecutionError(sql, sql=sql)
    return list(result or [])


def _execute_with_columns(connection, sql, db_type):
    execute = connection.execute_query_and_get_column_names_without_timeout
    if db_type == "mysql":
        return _mysql_call(connection, sql, execute)
    return execute(sql)


def _coerce_specimen(specimen):
    if isinstance(specimen, dict):
        return SimpleNamespace(**deepcopy(specimen))
    return specimen


def _specimen_queries(specimen):
    specimen = _coerce_specimen(specimen)
    queries = getattr(specimen, "data_retrieve_list", None)
    if queries is None:
        getter = getattr(specimen, "get_data_reteieve_list", None)
        if getter is not None:
            queries = getter()
    if not queries:
        queries = [getattr(specimen, "data_retrieve", "")]
    if isinstance(queries, str):
        queries = [queries]
    return [sql.strip() for sql in queries if isinstance(sql, str) and sql.strip()]


def _set_specimen_field(specimen, name, value, setter=None):
    method = getattr(specimen, setter or f"set_{name}", None)
    if callable(method):
        method(value)
    else:
        setattr(specimen, name, value)


def update_specimen_query_result(specimen: Specimen, connection, db_type="sqlite"):
    specimen = _coerce_specimen(specimen)
    queries = _specimen_queries(specimen)
    if not queries:
        return False
    sql = random.choice(queries)
    if db_type == "sqlite":
        sql = replaceRandomWithSpecificValue(sql)
    return update_specimen_query_result_with_sql(sql, specimen, connection, db_type)


def update_specimen_query_result_with_sql(sql, specimen: Specimen, connection, db_type="sqlite"):
    if not isinstance(sql, str) or not sql.strip():
        return False
    specimen = _coerce_specimen(specimen)
    result = _execute_with_columns(connection, sql.strip(), db_type)
    if not isinstance(result, dict) or result.get("status") != "ok":
        return False
    rows = list(result.get("result") or [])
    columns = list(result.get("column_names") or [])
    types = [[type(value).__name__ for value in row] for row in rows]
    _set_specimen_field(
        specimen, "retrieve_result", rows if len(rows) <= 100 else [], "set_retrieval_result"
    )
    _set_specimen_field(specimen, "result_lines", len(rows))
    _set_specimen_field(specimen, "column_names", columns)
    _set_specimen_field(specimen, "result_columns", len(columns))
    _set_specimen_field(specimen, "result_types", types)
    _set_specimen_field(specimen, "data_retrieve", sql.strip())
    return specimen


def validate_query(sql, connection, db_type="sqlite"):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import validate_query as validate_duckdb_query

        return validate_duckdb_query(connection, sql)
    try:
        result = _execute_with_columns(connection, sql.strip(), db_type)
        return isinstance(result, dict) and result.get("status") == "ok"
    except MySQLConnectionLost:
        raise
    except Exception:
        return False


def _mysql_identifier(name):
    return "`" + str(name).replace("`", "``") + "`"


def _mysql_metadata_text(value, connection):
    if isinstance(value, bytes):
        raw = getattr(connection, "conn", connection)
        encoding = getattr(raw, "encoding", None) or "utf-8"
        return value.decode(encoding)
    if not isinstance(value, str):
        raise TypeError(f"Expected metadata text, got {type(value).__name__}")
    return value


def get_table_columns(table_name, connection, db_type="sqlite"):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import metadata

        return metadata(connection, table_name)
    if db_type == "mysql":
        table_name = _mysql_metadata_text(table_name, connection)
        rows = _query_rows(
            connection, f"SHOW COLUMNS FROM {_mysql_identifier(table_name)}", db_type
        )
        return [_mysql_metadata_text(row[0], connection) for row in rows]
    if db_type == "sqlite":
        quoted = str(table_name).replace("'", "''")
        rows = _query_rows(connection, f"PRAGMA table_info('{quoted}');")
        return [row[1] for row in rows]
    raise ValueError(f"Unsupported database type: {db_type}")


def get_table_columns_map(connection, db_type="sqlite"):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import metadata

        return metadata(connection)
    if db_type == "mysql":
        tables = _query_rows(connection, "SHOW FULL TABLES", db_type)
        columns_map = {}
        logger = LoggerManager.get_logger("sql")
        for table_name, table_type in tables:
            if table_name is None:
                continue
            table_name = _mysql_metadata_text(table_name, connection)
            table_type = _mysql_metadata_text(table_type, connection).upper()
            try:
                columns_map[table_name] = get_table_columns(table_name, connection, db_type)
            except MySQLConnectionLost:
                raise
            except SQLExecutionError as error:
                missing_table = error.error_number in {1051, 1146}
                invalid_view = table_type == "VIEW" and error.error_number == 1356
                if not (missing_table or invalid_view):
                    raise
                logger.warning(
                    "Skipping MySQL metadata for %s %r (errno=%s): %s",
                    table_type,
                    table_name,
                    error.error_number,
                    error,
                )
        return columns_map
    elif db_type == "sqlite":
        tables = _query_rows(connection, "SELECT name FROM sqlite_master WHERE type='table';")
        tables += _query_rows(connection, "SELECT name FROM sqlite_temp_master WHERE type='table';")
    else:
        raise ValueError(f"Unsupported database type: {db_type}")
    return {
        row[0]: get_table_columns(row[0], connection, db_type)
        for row in tables
        if row[0] is not None
    }


def _mysql_error_key(error):
    if error.args and isinstance(error.args[0], int):
        return error.args[0]
    return (type(error).__name__, str(error))


def _execute_for_comparison(connection, sql, db_type):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import comparison

        return comparison(connection, sql)
    try:
        if db_type == "mysql":
            rows = _mysql_call(connection, sql.strip(), connection.execute_query_and_catch_error)
            return (list(rows), None, None)
        return (list(connection.execute_query_and_catch_error(sql.strip())), None, None)
    except MySQLConnectionLost:
        raise
    except Exception as error:
        if db_type == "mysql":
            return (None, str(error), _mysql_error_key(error))
        message = error.args[0] if isinstance(error, sqlite3.Error) else str(error)
        return (None, message, ResultValidationHelper.normalize_sqlite_error(message))


def _is_deterministic_query(sql, db_type):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_rules import eligible

        return eligible(sql)
    if db_type == "sqlite":
        return "random" not in sql.lower()
    try:
        ast = sqlglot.parse_one(sql, read=db_type)
    except sqlglot.errors.ParseError:
        return False
    if not isinstance(ast, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        return False
    nondeterministic = {
        "RAND",
        "RANDOM",
        "RANDOM_BYTES",
        "UUID",
        "UUID_SHORT",
        "SYSDATE",
        "NOW",
        "CURRENT_TIMESTAMP",
        "CURRENT_TIME",
        "CURRENT_DATE",
        "CURDATE",
        "CURTIME",
        "UTC_DATE",
        "UTC_TIME",
        "UTC_TIMESTAMP",
        "SLEEP",
        "BENCHMARK",
        "LAST_INSERT_ID",
        "FOUND_ROWS",
        "ROW_COUNT",
    }
    for node in ast.walk():
        if isinstance(node, exp.Func):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            if name.upper() in nondeterministic:
                return False
        if isinstance(node, (exp.PropertyEQ, exp.Into)) or node.args.get("locks"):
            return False
    return True


def sql_transform_distinct(sql, db_type="sqlite"):
    ast = sqlglot.parse_one(sql, read=db_type)
    if isinstance(ast, exp.Select) and ast.args.get("distinct") is None:
        ast.set("distinct", exp.Distinct())
        return ast.sql(dialect=db_type)
    else:
        return False


def _cleanup_mysql_database(connection, database, server, session_lost, logger):
    cleanup_connection = None
    sql = f"DROP DATABASE IF EXISTS {_mysql_identifier(database)}"
    try:
        if not session_lost:
            try:
                _query_rows(connection, sql, "mysql")
                return
            except MySQLConnectionLost:
                session_lost = True
        if session_lost:
            try:
                connection.close()
            except Exception as error:
                logger.warning("Could not close failed MySQL session: %s", error)
            process = getattr(server, "proc", None)
            if process is not None and process.poll() is not None:
                logger.warning("Server has exited; database %s could not be removed", database)
                return
            from src.extractor.mysql.mysql_connection import MySQLConnection

            cleanup_connection = MySQLConnection(server, query_timeout=5)
            cleanup_connection.connect()
            _query_rows(cleanup_connection, sql, "mysql")
    except Exception as error:
        logger.warning("Could not remove chain database %s: %s", database, error)
    finally:
        if cleanup_connection is not None:
            try:
                cleanup_connection.close()
            except Exception as error:
                logger.warning("Could not close cleanup connection: %s", error)


def _recover_mysql_server(server, owns_server, logger):
    process = getattr(server, "proc", None)
    if process is None or process.poll() is None:
        return
    if not owns_server:
        raise SQLExecutionError(
            "The externally supplied MySQL server exited; restart it before resuming."
        )
    logger.warning(
        "MySQL process exited with code %s; starting it for the next chain", process.poll()
    )
    try:
        server.start()
    except Exception as error:
        raise SQLExecutionError(
            f"Could not restart MySQL after connection failure: {error}"
        ) from error


@evaluation.instrument_chain
def transform_one_chain(
    specimen_chain: list,
    iteration_count: int,
    replace_prob=0.5,
    iter_each=1,
    test_type="db",
    db_type="sqlite",
    server=None,
    max_iterations=5,
    single_iteration_max_repeat=200,
    backup_dir="bug_report_backup",
    *,
    experiment=None,
):
    max_iterations = evaluation.configured("max_iterations", max_iterations)
    single_iteration_max_repeat = evaluation.configured(
        "repeats_per_context", single_iteration_max_repeat
    )
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import (
            transform_one_chain as transform_duckdb_chain,
        )

        return transform_duckdb_chain(
            specimen_chain,
            iteration_count,
            replace_prob,
            iter_each,
            test_type,
            server,
            max_iterations,
            single_iteration_max_repeat,
            None if os.fspath(backup_dir) == "bug_report_backup" else backup_dir,
            core=globals(),
        )
    if db_type.lower() == "tidb":
        if server is None:
            raise ValueError(
                "TiDB requires a started TiDBServer; use run_transform_chain or pass server."
            )
        db_type = "mysql"
    if db_type.lower() == "mariadb":
        if server is None:
            raise ValueError(
                "MariaDB requires a started MariaDBServer; use run_transform_chain or pass server."
            )
        db_type = "mysql"
    db_type = db_type.lower()
    if db_type not in {"sqlite", "mysql"}:
        raise ValueError(f"Unsupported database type: {db_type}")
    if not specimen_chain:
        return ([], False)
    if db_type == "mysql" and server is None:
        raise ValueError(
            "MySQL requires a started MySQLServer; use run_transform_chain or pass server."
        )
    specimen_chain = [_coerce_specimen(specimen) for specimen in specimen_chain]
    if evaluation.recording():
        identity = vars(server).get("version") if hasattr(server, "__dict__") else None
        evaluation.note("samples", specimen_chain, db_type, identity)
    sql_logger = LoggerManager.get_logger("sql")
    sql_logger.info("Start iteration%s...", iteration_count)
    connection_pool = ConnectionPool(logger=sql_logger, db_type=db_type, server=server)
    main_connection = None
    mysql_database = None
    query_chain = []
    has_find_bug_reported = False
    session_lost = False
    context = {"phase": "connect"}
    try:
        alias = PrefixGenerator().next()
        if db_type == "mysql":
            main_connection = _mysql_call(
                None, "CONNECT", lambda _: connection_pool.create_new_connection(alias)
            )
        else:
            main_connection = connection_pool.create_new_connection(alias)
        if db_type == "mysql":
            database = f"transformer_{uuid4().hex}"
            context = {"phase": "create_database", "database": database}
            _query_rows(main_connection, f"CREATE DATABASE {_mysql_identifier(database)}", db_type)
            mysql_database = database
            _query_rows(main_connection, f"USE {_mysql_identifier(database)}", db_type)
        for specimen_index, specimen in enumerate(specimen_chain):
            context = {
                "phase": "setup",
                "specimen_index": specimen_index,
                "file_name": getattr(specimen, "file_name", None),
                "source_query_file": getattr(specimen, "source_query_file", None),
            }
            for statement_index, sql in enumerate(getattr(specimen, "data_modify", []) or []):
                if not isinstance(sql, str) or not sql.strip():
                    continue
                context["statement_index"] = statement_index
                sql_logger.info("Setup specimen %s: %s", specimen_index, sql)
                result = _execute_statement(main_connection, sql.strip(), db_type)
                evaluation.note("setup_result", specimen_index, statement_index, result)
                if isinstance(result, dict) and result.get("status") != "ok":
                    sql_logger.warning(
                        "Setup failed for specimen %s: %s; %s",
                        specimen_index,
                        sql,
                        result.get("error", result.get("status")),
                    )
            context["phase"] = "commit"
            _commit_specimen(main_connection, db_type)
        context = {"phase": "metadata"}
        table_columns_map = get_table_columns_map(main_connection, db_type)
        evaluation.note("schema", table_columns_map)
        retrieve_sqls = []
        for index, specimen in enumerate(specimen_chain):
            context = {
                "phase": "validate_retrieval",
                "specimen_index": index,
                "file_name": getattr(specimen, "file_name", None),
            }
            for sql in _specimen_queries(specimen):
                if not _is_deterministic_query(sql, db_type):
                    continue
                if validate_query(sql, main_connection, db_type):
                    retrieve_sqls.append((index, sql))
                try:
                    distinct_sql = sql_transform_distinct(sql, db_type)
                except sqlglot.errors.ParseError as error:
                    sql_logger.warning("Skipping unsupported DISTINCT conversion: %s", error)
                    continue
                if distinct_sql and validate_query(distinct_sql, main_connection, db_type):
                    retrieve_sqls.append((index, distinct_sql))
        evaluation.note("pool", retrieve_sqls)
        if not retrieve_sqls:
            sql_logger.warning("No executable retrieval SQL for Sample%s", iteration_count)
            return ([], False)
        for repeat in range(single_iteration_max_repeat):
            evaluation.check_budget()
            sql_logger.info("Start iteration%s-%s...", iteration_count, repeat)
            index, current_sql = random.choice(retrieve_sqls)
            selected_sql, initial_index = (current_sql, index)
            context = {"phase": "read_original", "specimen_index": index, "repeat": repeat}
            if db_type == "sqlite":
                current_sql = replaceRandomWithSpecificValue(current_sql)
            current_specimen = update_specimen_query_result_with_sql(
                current_sql, specimen_chain[index], main_connection, db_type
            )
            if current_specimen is False:
                evaluation.note("add", "initial_queries_rejected")
                sql_logger.warning("Initial query no longer executes: %s", current_sql)
                continue
            if current_specimen.result_lines > 100:
                ast = sqlglot.parse_one(current_sql, read=db_type)
                source = exp.Subquery(this=ast)
                if db_type == "mysql":
                    source = source.as_(Subquery_alias_formatter.get_alias())
                current_sql = (
                    exp.select(exp.Count(this=exp.Star())).from_(source).sql(dialect=db_type)
                )
            matcher = build_matcher(db_type)
            query_chain = [current_sql]
            evaluation.note("begin_chain", current_sql, initial_index, repeat, selected_sql)
            for step in range(max_iterations):
                evaluation.note("begin_step", current_sql, repeat, step)
                if evaluation.composition_enabled():
                    index, replace_sql = random.choice(retrieve_sqls)
                    context = {
                        "phase": "read_replacement",
                        "specimen_index": index,
                        "repeat": repeat,
                        "step": step,
                    }
                    with evaluation.observation():
                        case_b = update_specimen_query_result_with_sql(
                            replace_sql, specimen_chain[index], main_connection, db_type
                        )
                    evaluation.note("source", index, replace_sql, case_b)
                    if not case_b:
                        evaluation.note("reject", "observation_rejected")
                        continue
                else:
                    case_b = evaluation.empty_specimen()
                try:
                    replacers = {
                        "int_literal": IntLiteralReplacer(case_b, db_type=db_type),
                        "logic_expr": LogicReplacer(
                            case_b, db_type=db_type, table_columns_map=table_columns_map
                        ),
                        "from_clause": FromClauseReplacer(case_b, db_type=db_type),
                        "select_without_union": CompoundReplacer(case_b, db_type=db_type),
                        "other": LogicReplacer(
                            case_b, db_type=db_type, table_columns_map=table_columns_map
                        ),
                    }
                    transformer = QueryTransformer(
                        matcher,
                        replacers,
                        replace_prob=replace_prob,
                        max_iters=iter_each,
                        table_columns_map=table_columns_map,
                        db_type=db_type,
                    )
                    next_ast = transformer.transform(current_sql)
                    next_sql = next_ast.sql(dialect=db_type)
                    evaluation.note("generated", next_sql)
                except (
                    sqlglot.errors.SqlglotError,
                    SQLParseSkip,
                    RecursionError,
                    ValueError,
                ) as error:
                    evaluation.note("reject", "generation_rejected", str(error))
                    LoggerManager.get_logger("parse_error").error(
                        "Transformation skipped for %s: %s", current_sql, error
                    )
                    continue
                if getattr(server, "backend", None) == "tidb":
                    from src.extractor.tidb.transformer_adapter import validate_generated_query

                    if not validate_generated_query(
                        main_connection,
                        next_sql,
                        mysql_call=_mysql_call,
                        mysql_error_number=_mysql_error_number,
                    ):
                        evaluation.note("reject", "tidb_plan_rejected", generated_sql=next_sql)
                        continue
                sql_logger.info(
                    "Before: %s\nAfter: %s\nReplacement source: %s",
                    current_sql,
                    next_sql,
                    case_b.data_retrieve if evaluation.composition_enabled() else None,
                )
                context = {
                    "phase": "compare_original",
                    "repeat": repeat,
                    "step": step,
                    "original_sql": current_sql,
                    "transformed_sql": next_sql,
                }
                original_rows, original_error, original_key = _execute_for_comparison(
                    main_connection, current_sql, db_type
                )
                context["phase"] = "compare_transformed"
                target_rows, target_error, target_key = _execute_for_comparison(
                    main_connection, next_sql, db_type
                )
                mismatch_logger = LoggerManager.get_logger("mismatch")
                ignored_sqlite_errors = {
                    "row value misused",
                    "sub-select returns 2 columns - expected 1",
                }
                ignore_target = db_type == "sqlite" and target_error in ignored_sqlite_errors
                outcome = "equivalent"
                if original_error is not None or target_error is not None:
                    outcome = "ignored_error" if ignore_target else "same_error"
                    if original_key != target_key and (not ignore_target):
                        outcome = "error_mismatch"
                        mismatch_logger.error(
                            "Exception found in Sample%s. Error type mismatch!\nFirst query: %s\nError (%s): %s\nSecond query: %s\nError (%s): %s",
                            iteration_count,
                            current_sql,
                            original_key,
                            original_error,
                            next_sql,
                            target_key,
                            target_error,
                        )
                        has_find_bug_reported = True
                else:
                    try:
                        ResultValidationHelper.result_validation(
                            original_rows, target_rows, current_sql, next_sql, iteration_count
                        )
                    except AssertionError as error:
                        outcome = "result_mismatch"
                        mismatch_logger.error(error)
                        has_find_bug_reported = True
                evaluation.note(
                    "result",
                    current_sql,
                    next_sql,
                    original_rows,
                    target_rows,
                    original_error,
                    target_error,
                    outcome,
                )
                query_chain.append(next_sql)
                current_sql = next_sql
            evaluation.note("finish_chain")
        return (query_chain, has_find_bug_reported)
    except MySQLConnectionLost as error:
        session_lost = True
        sql_logger.error("Abandoning Sample%s during %s: %s", iteration_count, context, error)
        raise
    finally:
        if main_connection is not None and mysql_database is not None:
            _cleanup_mysql_database(
                main_connection, mysql_database, server, session_lost, sql_logger
            )
        try:
            connection_pool.delete_all()
        except Exception as error:
            sql_logger.warning("Could not close connection pool: %s", error)
        finally:
            Subquery_alias_formatter.clear()
            sql_logger.info("reset_db")


@evaluation.instrument_run
def run_transform_chain(
    specimen_path,
    max_iters_one_iteration=1000,
    chain_length=20,
    replace_prob=0.5,
    iter_each=1,
    test_type="db",
    db_type="sqlite",
    mysql_build_dir=None,
    server=None,
    jump_path=None,
    mariadb_basedir=None,
    mariadb_workdir=None,
    log_dir="logs",
    backup_dir="bug_report_backup",
    tidb_binary=None,
    tidb_workdir=None,
    duckdb_workdir=None,
    duckdb_timeout=None,
    duckdb_rounds=20,
    *,
    experiment=None,
):
    if db_type.lower() == "duckdb":
        from src.extractor.duckdb.transformer_adapter import (
            run_transform_chain as run_duckdb_transform,
        )

        return run_duckdb_transform(
            specimen_path,
            core=globals(),
            server=server,
            workdir=duckdb_workdir,
            timeout=duckdb_timeout,
            rounds=duckdb_rounds,
            max_iters_one_iteration=max_iters_one_iteration,
            chain_length=chain_length,
            replace_prob=replace_prob,
            iter_each=iter_each,
            test_type=test_type,
            jump_path=jump_path,
            log_dir=log_dir,
            backup_dir=backup_dir,
        )
    log_dir = os.path.abspath(os.fspath(log_dir))
    backup_dir = os.path.abspath(os.fspath(backup_dir))
    log_real, backup_real = (os.path.realpath(log_dir), os.path.realpath(backup_dir))
    if os.path.commonpath([log_real, backup_real]) in {log_real, backup_real}:
        raise ValueError("log_dir and backup_dir must be separate, non-nested directories")
    if db_type.lower() == "tidb":
        from src.extractor.tidb.transformer_adapter import run_tidb_transform

        return run_tidb_transform(
            run_transform_chain,
            specimen_path,
            server=server,
            binary=tidb_binary,
            workdir=tidb_workdir,
            jump_path=jump_path,
            max_iters_one_iteration=max_iters_one_iteration,
            chain_length=chain_length,
            replace_prob=replace_prob,
            iter_each=iter_each,
            test_type=test_type,
            log_dir=log_dir,
            backup_dir=backup_dir,
        )
    if db_type.lower() == "mariadb":
        from src.extractor.mariadb.transformer_adapter import run_mariadb_transform

        return run_mariadb_transform(
            run_transform_chain,
            specimen_path,
            server=server,
            basedir=mariadb_basedir,
            workdir=mariadb_workdir,
            jump_path=jump_path,
            max_iters_one_iteration=max_iters_one_iteration,
            chain_length=chain_length,
            replace_prob=replace_prob,
            iter_each=iter_each,
            test_type=test_type,
            log_dir=log_dir,
            backup_dir=backup_dir,
        )
    db_type = db_type.lower()
    if db_type not in {"sqlite", "mysql"}:
        raise ValueError(f"Unsupported database type: {db_type}")
    owns_server = False
    if db_type == "mysql" and server is None:
        from src.extractor.mysql.mysql_connection import MySQLServer

        build_dir = mysql_build_dir or os.environ.get("MYSQL_BUILD_DIR")
        if not build_dir:
            raise ValueError(
                "Set mysql_build_dir or MYSQL_BUILD_DIR to your MySQL build directory."
            )
        server = MySQLServer(build_dir=build_dir, keep_tmp=False)
        owns_server = True
    if jump_path is None:
        jump_path = os.environ.get("SPECIMEN_JUMP_PATH", None)
    try:
        if owns_server:
            server.start()
        restart_times = 0
        while True:
            round_limit = evaluation.configured(
                "max_rounds", None if evaluation.configured("duration_seconds", None) else 20
            )
            if round_limit is not None and restart_times >= round_limit:
                print(f"Completed {restart_times} rounds.")
                break
            sampler = SpecimenSampler(
                specimen_path, sample_size=max(200, chain_length), jump_path=jump_path
            )
            failure_times = 0
            bug_found_specimens = []
            LoggerManager.init(log_dir=log_dir)
            for i in range(max_iters_one_iteration):
                with evaluation.measured_round((restart_times, i), sampling_included=True):
                    specimen_chain = sampler.pick_n(chain_length)
                    if not os.path.exists(os.path.join(log_dir, "samplers")):
                        os.makedirs(os.path.join(log_dir, "samplers"))
                    with open(
                        os.path.join(os.path.join(log_dir, "samplers"), f"sampler{i}.txt"), "w"
                    ) as f:
                        for specimen in specimen_chain:
                            f.write(
                                json.dumps(
                                    specimen if isinstance(specimen, dict) else specimen.to_json()
                                )
                                + "\n"
                            )
                    try:
                        query_chain, has_find_bug_reported = transform_one_chain(
                            specimen_chain,
                            i,
                            replace_prob,
                            iter_each,
                            test_type=test_type,
                            db_type=db_type,
                            server=server if db_type == "mysql" else None,
                            backup_dir=backup_dir,
                        )
                    except (
                        IndexError,
                        sqlite3.DatabaseError,
                        AttributeError,
                        SQLExecutionError,
                    ) as e:
                        print(f"Error occurred while transforming chain: {e}")
                        if isinstance(e, MySQLConnectionLost):
                            print(f"Lost connection: {e}")
                            _recover_mysql_server(
                                server, owns_server, LoggerManager.get_logger("sql")
                            )
                        failure_times += 1
                        if failure_times >= 3:
                            print("Too many failures, exiting...")
                            if not os.path.exists(
                                os.path.join(backup_dir, "iteration_{}".format(restart_times))
                            ):
                                os.makedirs(
                                    os.path.join(backup_dir, "iteration_{}".format(restart_times))
                                )
                            for j in bug_found_specimens:
                                shutil.copy(
                                    os.path.join(
                                        os.path.join(log_dir, "samplers"), f"sampler{j}.txt"
                                    ),
                                    os.path.join(
                                        os.path.join(
                                            backup_dir, "iteration_{}".format(restart_times)
                                        ),
                                        f"sampler{j}.txt",
                                    ),
                                )
                            shutil.copy(
                                os.path.join(log_dir, "mismatch.log"),
                                os.path.join(
                                    os.path.join(backup_dir, "iteration_{}".format(restart_times)),
                                    "mismatch.log",
                                ),
                            )
                            restart_times += 1
                            break
                        continue
                    if has_find_bug_reported:
                        bug_found_specimens.append(i)
            if failure_times < 3:
                if not os.path.exists(
                    os.path.join(backup_dir, "iteration_{}".format(restart_times))
                ):
                    os.makedirs(os.path.join(backup_dir, "iteration_{}".format(restart_times)))
                for j in bug_found_specimens:
                    shutil.copy(
                        os.path.join(os.path.join(log_dir, "samplers"), f"sampler{j}.txt"),
                        os.path.join(
                            os.path.join(backup_dir, "iteration_{}".format(restart_times)),
                            f"sampler{j}.txt",
                        ),
                    )
                shutil.copy(
                    os.path.join(log_dir, "mismatch.log"),
                    os.path.join(
                        os.path.join(backup_dir, "iteration_{}".format(restart_times)),
                        "mismatch.log",
                    ),
                )
                restart_times += 1
        return
    finally:
        if owns_server:
            server.stop()
