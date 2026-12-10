from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
from decimal import Decimal
import gzip
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import sqlglot
from sqlglot import exp

from src import Transformer as core
from src import evaluation_runtime as evaluation
from src.evaluation_runtime import ExperimentOptions


CHAIN = [
    dict(
        file_name="first",
        data_modify=["CREATE TABLE t(a INT)", "INSERT INTO t VALUES (0), (1), (2)"],
        data_retrieve="SELECT a + 7 AS v FROM t WHERE a > 0",
        data_retrieve_list=["SELECT a + 7 AS v FROM t WHERE a > 0"],
    ),
    dict(
        file_name="second",
        data_modify=["CREATE TABLE d(x INT)", "INSERT INTO d VALUES (13)"],
        data_retrieve="SELECT x FROM d",
        data_retrieve_list=["SELECT x FROM d"],
    ),
]


@contextmanager
def directory(path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def execute_chain(root, options=None):
    work = root / "work"
    (work / "extractor/testdir").mkdir(parents=True)
    core.LoggerManager.init(root / "logs")
    trace = []
    original_init = core.Sqlite3Connection.__init__

    def traced_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.conn.set_trace_callback(trace.append)

    random.seed(42)
    core.Subquery_alias_formatter.clear()
    with directory(work), redirect_stdout(io.StringIO()), patch.object(
        core.Sqlite3Connection, "__init__", traced_init
    ):
        result = core.transform_one_chain(
            deepcopy(CHAIN),
            0,
            replace_prob=1,
            max_iterations=3,
            single_iteration_max_repeat=4,
            backup_dir=root / "backup",
            experiment=options,
        )
    return result, trace, random.getstate()


class EvaluationRuntimeTests(unittest.TestCase):
    def test_invalid_limits_and_event_paths(self):
        for name in [
            "duration_seconds",
            "max_contexts",
            "max_rounds",
            "max_iterations",
            "repeats_per_context",
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                ExperimentOptions(**{name: 0})
        for value in [float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                ExperimentOptions(duration_seconds=value)
        with self.assertRaises(ValueError):
            ExperimentOptions(max_contexts=1.5)
        with self.assertRaises(ValueError):
            ExperimentOptions(record_events=True)

    def test_typed_results_are_json_safe_and_leave_values_untouched(self):
        original = {("date", 1): [Decimal("1.000"), b"\x00\xff", date(2026, 1, 2), float("nan")]}
        encoded = evaluation.typed(original)
        json.dumps(encoded, allow_nan=False)
        self.assertIsInstance(next(iter(original)), tuple)
        self.assertIsInstance(original[("date", 1)][0], Decimal)
        self.assertEqual(encoded["$mapping"][0][1][0], {"$decimal": "1.000"})

    def test_legacy_path_never_starts_experiment_runtime(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            evaluation.Runtime, "start", side_effect=AssertionError("unexpected experiment")
        ):
            execute_chain(Path(tmp))
        self.assertIsNone(evaluation.current())

    def test_recording_preserves_all_sql_rng_and_oracle_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = execute_chain(root / "legacy")
            no_recording = execute_chain(root / "controls", ExperimentOptions())
            options = ExperimentOptions(
                output_dir=root / "recorded/evaluation", record_events=True, trace_all=True
            )
            recorded = execute_chain(root / "recorded", options)
            self.assertEqual(legacy, no_recording)
            self.assertEqual(legacy, recorded)
            manifest = json.loads((Path(options.output_dir) / "run_manifest.json").read_text())
            self.assertIn("src/evaluation_runtime.py", manifest["source_files"])
            self.assertTrue((Path(options.output_dir) / "source_snapshot.tar.gz").is_file())
            summary = json.loads((Path(options.output_dir) / "summary.json").read_text())
            self.assertGreater(summary["counts"]["successful_comparisons"], 0)
            self.assertEqual(summary["totals"]["observation_calls"], 12)
            self.assertLessEqual(
                summary["totals"]["observation_seconds"], summary["totals"]["round_total_seconds"]
            )
            self.assertEqual(len(list((Path(options.output_dir) / "traces").glob("*.gz"))), 4)

    def test_ablation_skips_actual_observation_calls_but_keeps_valid_transformations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = ExperimentOptions(
                output_dir=root / "evaluation", query_composition=False, trace_all=True
            )
            with patch.object(
                core,
                "update_specimen_query_result_with_sql",
                wraps=core.update_specimen_query_result_with_sql,
            ) as reads:
                result, _, _ = execute_chain(root, options)
            self.assertEqual(reads.call_count, 4)
            self.assertGreater(len(result[0]), 1)
            summary = json.loads((root / "evaluation/summary.json").read_text())
            self.assertEqual(summary["totals"]["observation_calls"], 0)
            self.assertGreater(summary["counts"]["changed_comparisons"], 0)
            for path in (root / "evaluation/traces").glob("*.gz"):
                with gzip.open(path, "rt") as stream:
                    chain = json.load(stream)
                tables = {
                    t.name for t in sqlglot.parse_one(chain["initial_query"]).find_all(exp.Table)
                }
                for step in chain["steps"]:
                    self.assertNotIn("additional_query", step)
                    for action in step["actions"]:
                        self.assertNotIn(action["mutation"], {"int_literal", "from_clause"})
                    if "after" in step:
                        self.assertLessEqual(
                            {t.name for t in sqlglot.parse_one(step["after"]).find_all(exp.Table)},
                            tables,
                        )

    def test_mismatch_keeps_complete_context_chain_results_and_candidate_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(
                core.ResultValidationHelper,
                "result_validation",
                side_effect=AssertionError("injected mismatch"),
            ):
                execute_chain(root, ExperimentOptions(output_dir=root / "evaluation"))
            index = [
                json.loads(line)
                for line in (root / "evaluation/candidates.jsonl").read_text().splitlines()
            ]
            self.assertTrue(index)
            first = index[0]
            self.assertEqual(first["kind"], "result_mismatch")
            self.assertGreaterEqual(first["elapsed_seconds"], 0)
            with gzip.open(root / "evaluation" / first["evidence"], "rt") as stream:
                candidate = json.load(stream)
            self.assertTrue((root / "evaluation" / candidate["context"]["samples_path"]).is_file())
            self.assertIn("additional_query", candidate["query_chain"]["steps"][-1])
            self.assertIn("original_result", candidate)
            self.assertIn("actions", candidate["query_chain"]["steps"][-1])
            self.assertEqual(candidate["validation_status"], "unvalidated; not a unique defect")

    def test_disabling_timing_still_counts_observations_and_does_not_report_a_zero_fraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            execute_chain(
                root, ExperimentOptions(output_dir=root / "evaluation", measure_observations=False)
            )
            summary = json.loads((root / "evaluation/summary.json").read_text())
            self.assertEqual(summary["totals"]["observation_calls"], 12)
            self.assertIsNone(summary["observation_fraction"])
            self.assertFalse(summary["observation_timing_enabled"])

    def test_caught_chain_failure_is_counted(self):
        @evaluation.instrument_chain
        def chain(specimen_chain, iteration_count):
            raise LookupError("caught by legacy runner")

        @evaluation.instrument_run
        def run(*, experiment=None):
            with evaluation.measured_round(0, sampling_included=True):
                try:
                    chain([], 0)
                except LookupError:
                    pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run(experiment=ExperimentOptions(output_dir=root / "evaluation"))
            summary = json.loads((root / "evaluation/summary.json").read_text())
            self.assertEqual(summary["counts"]["execution_failures"], 1)
            self.assertEqual(summary["candidate_files"], 0)

    def test_context_limit_and_exception_cleanup(self):
        visited = []

        @evaluation.instrument_run
        def run(*, experiment=None):
            for i in range(10):
                with evaluation.measured_round(i, sampling_included=True):
                    visited.append(i)

        with tempfile.TemporaryDirectory() as tmp:
            result = run(
                experiment=ExperimentOptions(output_dir=Path(tmp) / "evaluation", max_contexts=2)
            )
            self.assertEqual(result["status"], "stopped:max_contexts")
            self.assertEqual(visited, [0, 1])
            self.assertIsNone(evaluation.current())
            timings = (Path(tmp) / "evaluation/timings.jsonl").read_text().splitlines()
            self.assertEqual(len(timings), 2)

    def test_output_cannot_be_inside_cleared_logs_and_existing_runs_are_not_overwritten(self):
        @evaluation.instrument_run
        def run(*, log_dir, experiment=None):
            raise AssertionError("must not enter runner")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "non-nested"):
                run(
                    log_dir=root / "logs",
                    experiment=ExperimentOptions(output_dir=root / "logs/evaluation"),
                )
            self.assertFalse((root / "logs").exists())
            output = root / "existing"
            output.mkdir()
            (output / "sentinel").write_text("keep")
            with self.assertRaises(FileExistsError):
                run(log_dir=root / "logs", experiment=ExperimentOptions(output_dir=output))
            self.assertEqual((output / "sentinel").read_text(), "keep")

    def test_cooperative_time_limit(self):
        @evaluation.instrument_run
        def run(*, experiment=None):
            runtime = evaluation.current()
            runtime.deadline = 0
            evaluation.check_budget()
            self.fail("budget was not checked")

        result = run(experiment=ExperimentOptions(duration_seconds=1))
        self.assertEqual(result["status"], "stopped:duration_seconds")
        self.assertIsNone(evaluation.current())

    def test_source_round_error_does_not_change_exception_or_leave_active_state(self):
        @evaluation.instrument_run
        def run(*, experiment=None):
            with evaluation.measured_round(0):
                raise LookupError("existing failure")

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "evaluation"
            with self.assertRaisesRegex(LookupError, "existing failure"):
                run(experiment=ExperimentOptions(output_dir=output))
            self.assertIsNone(evaluation.current())
            self.assertEqual(json.loads((output / "summary.json").read_text())["status"], "failed")


class DuckDBEvaluationTests(unittest.TestCase):
    def setUp(self):
        from src.extractor.duckdb.runtime import runtime_python_path

        try:
            runtime_python_path()
        except (RuntimeError, ImportError):
            self.skipTest("DuckDB runtime is not installed")

    def execute(self, root, options=None):
        from src.extractor.duckdb.duckdb_connection import DuckDBEngine

        engine = DuckDBEngine(root / "db")
        core.LoggerManager.init(root / "logs")
        trace = []
        connect = engine.connect

        def traced_connection():
            connection = connect()
            execute = connection.execute_query

            def traced_sql(sql):
                trace.append(sql)
                return execute(sql)

            connection.execute_query = traced_sql
            return connection

        random.seed(42)
        core.Subquery_alias_formatter.clear()
        with redirect_stdout(io.StringIO()), patch.object(
            engine, "connect", side_effect=traced_connection
        ):
            result = core.transform_one_chain(
                deepcopy(CHAIN),
                0,
                db_type="duckdb",
                server=engine,
                replace_prob=1,
                max_iterations=3,
                single_iteration_max_repeat=4,
                backup_dir=root / "backup",
                experiment=options,
            )
        return result, trace, random.getstate(), engine.last_stats

    def test_recording_preserves_duckdb_sql_random_state_results_and_existing_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = self.execute(root / "legacy")
            observed = self.execute(
                root / "observed",
                ExperimentOptions(
                    output_dir=root / "observed/evaluation", trace_all=True, record_events=True
                ),
            )
            self.assertEqual(legacy, observed)
            summary = json.loads((root / "observed/evaluation/summary.json").read_text())
            self.assertGreater(summary["counts"]["successful_comparisons"], 0)
            self.assertEqual(summary["totals"]["observation_calls"], 12)
            self.assertEqual(summary["contexts_started"], 1)

    def test_ablation_covers_dynamic_duckdb_replacers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (queries, mismatch), trace, state, counts = self.execute(
                root,
                ExperimentOptions(
                    output_dir=root / "evaluation", query_composition=False, trace_all=True
                ),
            )
            summary = json.loads((root / "evaluation/summary.json").read_text())
            self.assertEqual(summary["totals"]["observation_calls"], 0)
            self.assertGreater(summary["counts"]["changed_comparisons"], 0)
            self.assertFalse(mismatch)
            for path in (root / "evaluation/traces").glob("*.gz"):
                with gzip.open(path, "rt") as stream:
                    query_chain = json.load(stream)
                for step in query_chain["steps"]:
                    self.assertNotIn("additional_query", step)
                    for action in step["actions"]:
                        self.assertNotIn(action["mutation"], {"int_literal", "from_clause"})


class EntrypointTests(unittest.TestCase):
    def test_long_server_socket_path_is_rejected_before_creating_output(self):
        from src.run_experiment import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus.jsonl"
            corpus.write_text("")
            output = root / ("long-output-" * 8)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(
                SystemExit
            ):
                main(["--db", "mysql", "--specimens", str(corpus), "--output", str(output)])
            self.assertFalse(output.exists())

    def test_duckdb_cli_keeps_workers_importable_after_chdir(self):
        from src.extractor.duckdb.runtime import runtime_python_path

        try:
            runtime_python_path()
        except (RuntimeError, ImportError):
            self.skipTest("DuckDB runtime is not installed")
        project = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus.jsonl"
            corpus.write_text("".join(json.dumps(x) + "\n" for x in CHAIN))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "src.run_experiment",
                    "--db",
                    "duckdb",
                    "--specimens",
                    str(corpus),
                    "--output",
                    str(root / "output"),
                    "--evaluate",
                    "--seed",
                    "42",
                    "--max-contexts",
                    "1",
                    "--sample-count",
                    "2",
                    "--max-iterations",
                    "3",
                    "--repeats-per-context",
                    "4",
                ],
                cwd=project,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=30,
            )
            self.assertEqual(process.returncode, 0, process.stdout)
            summary = json.loads((root / "output/evaluation/summary.json").read_text())
            self.assertGreater(
                summary["counts"].get("successful_comparisons", 0), 0, process.stdout
            )


if __name__ == "__main__":
    unittest.main()
