import sqlite3
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import sqlglot
from sqlglot import exp

from src.Transformer import QueryTransformer
from src.extractor.sqlite_extraction import extract_sql


class SQLiteAliasTests(unittest.TestCase):
    def test_count_alias_survives_actual_projection_mutation(self):
        sample = extract_sql(["CREATE TABLE t(x)", "SELECT COUNT(*) FROM t"])[0]
        sql = sample.data_retrieve_list[0]
        tree = sqlglot.parse_one(sql, read="sqlite")
        replacer = Mock(db_type="sqlite")
        replacer.replacement_builder.side_effect = lambda target_value, strategy: (
            exp.Case(
                ifs=[exp.If(this=exp.true(), true=target_value.copy())],
                default=exp.Literal.number(-1),
            )
        )
        transformer = QueryTransformer(SimpleNamespace(db_type="sqlite"), {"other": replacer})
        transformer.maybe_replace(
            (
                "columns_select",
                tree,
                None,
                {
                    "columns_select": tree.expressions,
                    "scope": {"outer_scopes": []},
                },
            )
        )
        db = sqlite3.connect(":memory:")
        try:
            for statement in sample.data_modify:
                db.execute(statement)
            name = db.execute(sql).description[0][0]
            self.assertEqual(name, "col1")
            self.assertEqual(exp.column(name).sql(dialect="sqlite"), "col1")
            for query in [sql, tree.sql(dialect="sqlite")]:
                self.assertEqual(db.execute(query).description[0][0], name)
                self.assertEqual(
                    db.execute(f"WITH c AS ({query}) SELECT col1 FROM c WHERE col1 = 0").fetchall(),
                    [(0,)],
                )
        finally:
            db.close()

    def test_union_and_multiple_outputs_receive_aliases(self):
        samples = extract_sql(["SELECT 1, 2 + 3 UNION ALL SELECT 4, 5"])
        sql = samples[0].data_retrieve_list[0]
        db = sqlite3.connect(":memory:")
        try:
            cursor = db.execute(sql)
            self.assertEqual([c[0] for c in cursor.description], ["col1", "col2"])
            self.assertEqual(cursor.fetchall(), [(1, 5), (4, 5)])
        finally:
            db.close()

    def test_broken_alias_reference_is_filtered_without_raw_fallback(self):
        stats = Counter()
        samples = extract_sql(["SELECT 1 AS original ORDER BY original", "SELECT 7"], stats=stats)
        self.assertEqual(samples[0].data_retrieve_list, ["SELECT 7 AS col1"])
        self.assertEqual(stats["verification_query_errors"], 1)

    def test_star_keeps_legacy_behavior(self):
        samples = extract_sql(["CREATE TABLE t(x)", "SELECT * FROM t"])
        self.assertEqual(samples[0].data_retrieve_list, ["SELECT * FROM t"])


if __name__ == "__main__":
    unittest.main()
