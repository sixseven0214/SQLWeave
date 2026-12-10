from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
import itertools
import logging
import os
from pathlib import Path
import random
import shutil
import time
from types import SimpleNamespace
from uuid import uuid4

import sqlglot
from sqlglot import exp

from .duckdb_connection import DuckDBEngine, DuckDBExecutionError, DuckDBSessionLost
from .duckdb_corpus import bounded_sql, parse_sql, Unsupported
from .runtime import DEFAULT_ROOT
from .transformer_rules import bag, comparable, components, eligible
from src import evaluation_runtime as evaluation


def metadata(connection, table_name=None):
    result = connection.execute_query(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema='main' AND table_catalog IN (current_database(), 'temp') "
        "ORDER BY table_name, ordinal_position"
    )
    if result["status"] != "ok":
        raise DuckDBExecutionError(result)
    columns = {}
    for name, column in result["result"]:
        columns.setdefault(name, []).append(column)
    return columns.get(table_name, []) if table_name is not None else columns


def validate_query(connection, sql):
    return connection.execute_query(sql)["status"] == "ok"


def comparison(connection, sql):
    result = connection.execute_query(sql)
    if result["status"] == "ok":
        return result["result"], None, None
    return None, result.get("error", result["status"]), result.get("error_type", result["status"])


def _core(namespace):
    return SimpleNamespace(**namespace) if isinstance(namespace, dict) else namespace


def _evidence_value(value):
    if isinstance(value, dict):
        if all(isinstance(key, str) for key in value):
            return {key: _evidence_value(item) for key, item in value.items()}
        return {
            "__duckdb_map__": [
                {
                    "key_type": f"{type(key).__module__}.{type(key).__qualname__}",
                    "key": _evidence_value(key),
                    "value": _evidence_value(item),
                }
                for key, item in value.items()
            ]
        }
    if isinstance(value, (list, tuple)):
        return [_evidence_value(item) for item in value]
    return value


def evidence(backup_dir, iteration, specimens, context, queries, error=None, **details):
    path = Path(backup_dir) / "duckdb_mismatches" / f"sample{iteration}_{uuid4().hex}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "backend": "duckdb",
        "iteration": iteration,
        "context": dict(context),
        "query_chain": list(queries),
        "error": str(error) if error else None,
        "specimens": [x if isinstance(x, dict) else vars(x) for x in specimens],
        **details,
    }
    payload = json.dumps(_evidence_value(report), ensure_ascii=False, indent=2, default=repr)
    pending = path.with_suffix(".json.pending")
    try:
        with pending.open("x", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    return str(path)


@bounded_sql
def render(sql):
    tree = parse_sql(sql).copy()
    if isinstance(tree, exp.Pivot):
        tree = exp.select(exp.Star()).from_(exp.Subquery(this=tree).as_("duckdb_source"))
    return tree.sql(dialect="duckdb", unsupported_level=sqlglot.ErrorLevel.RAISE)


def _stable(connection, sql):
    first = connection.execute_query(sql)
    if first["status"] != "ok":
        return first, False
    second = connection.execute_query(sql)
    return first, second["status"] == "ok" and bag(first) == bag(second)


@contextmanager
def _archive_mismatches(core, archive):
    logger = core.LoggerManager.get_logger("mismatch")
    handler = logging.FileHandler(archive / "mismatch.log", mode="w", encoding="utf-8")
    handler.setFormatter(logger.handlers[0].formatter)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()


class _ConsoleProgress:

    def __init__(self, round_index, rounds, iteration, iterations, total):
        self.label = f"round={round_index + 1}/{rounds} chain={iteration + 1}/{iterations}"
        self.total = total
        self.started = time.monotonic()
        self.last_print = None

    def __call__(self, context, stats, *, force=False):
        now = time.monotonic()
        if not force and self.last_print is not None and now - self.last_print < 10:
            return
        self.last_print = now
        position = ""
        if "repeat" in context:
            position += f' repeat={context["repeat"] + 1}/{context["repeat_total"]}'
        if "step" in context:
            position += f' step={context["step"] + 1}/{context["step_total"]}'
        comparisons = self.total.get("comparisons", 0) + stats.get("comparisons", 0)
        abandoned = self.total.get("abandoned", 0) + stats.get("abandoned", 0)
        print(
            f'[DuckDB] {self.label} phase={context["phase"]}{position} '
            f"comparisons={comparisons} abandoned={abandoned} "
            f"chain_elapsed={now - self.started:.1f}s",
            flush=True,
        )


@evaluation.instrument_chain
def transform_one_chain(
    specimen_chain,
    iteration_count,
    replace_prob=0.5,
    iter_each=1,
    test_type="db",
    server=None,
    max_iterations=5,
    single_iteration_max_repeat=200,
    backup_dir=None,
    *,
    core,
    progress=None,
):
    max_iterations = evaluation.configured("max_iterations", max_iterations)
    single_iteration_max_repeat = evaluation.configured(
        "repeats_per_context", single_iteration_max_repeat
    )
    core = _core(core)
    if not specimen_chain:
        return [], False
    if test_type != "db":
        raise ValueError('DuckDB supports test_type="db"')
    engine = server or DuckDBEngine(timeout=float(os.environ.get("DUCKDB_QUERY_TIMEOUT", "5")))
    if getattr(engine, "backend", None) != "duckdb":
        raise ValueError("DuckDB requires a DuckDBEngine, not another backend server")
    backup_dir = Path(backup_dir or DEFAULT_ROOT / "experiments/direct/bug_report_backup")
    if not core.LoggerManager._initialized:
        core.LoggerManager.init(
            str(DEFAULT_ROOT / "experiments" / f"direct_{uuid4().hex}" / "logs")
        )
    logger = core.LoggerManager.get_logger("sql")
    parse_logger = core.LoggerManager.get_logger("parse_error")
    mismatch_logger = core.LoggerManager.get_logger("mismatch")
    logger.info("Start iteration%s...", iteration_count)
    samples = [core._coerce_specimen(deepcopy(x)) for x in specimen_chain]
    rules, stats, queries, mismatch = components(core), Counter(), [], False
    context, connection = {"phase": "connect"}, None
    stats["chain_attempts"] += 1

    def notify():
        if progress is not None:
            progress(
                dict(context, repeat_total=single_iteration_max_repeat, step_total=max_iterations),
                stats,
            )

    try:
        notify()
        connection = engine.connect()
        evaluation.note("samples", samples, "duckdb", connection.runtime)
        logger.info("DuckDB runtime: %s", json.dumps(connection.runtime, sort_keys=True))
        if not getattr(engine, "_runtime_announced", False):
            runtime = connection.runtime
            print(
                f'[DuckDB] version={runtime["package_version"]} source_id={runtime["source_id"]} '
                f'python_path={runtime["python_path"]}',
                flush=True,
            )
            engine._runtime_announced = True
        stats["chains"] += 1
        for index, sample in enumerate(samples):
            context = {"phase": "setup", "specimen_index": index, "file_name": sample.file_name}
            for statement_index, sql in enumerate(getattr(sample, "data_modify", []) or []):
                if not isinstance(sql, str) or not sql.strip():
                    continue
                context.update(statement_index=statement_index, sql=sql)
                notify()
                logger.info("Setup specimen %s: %s", index, sql)
                result = connection.execute_query(sql)
                evaluation.note("setup_result", index, statement_index, result)
                if result["status"] != "ok":
                    raise DuckDBExecutionError(result, sql)
            connection.commit()
        context = {"phase": "metadata"}
        notify()
        columns = metadata(connection)
        evaluation.note("schema", columns)
        retrievals = []
        for index, sample in enumerate(samples):
            for raw in core._specimen_queries(sample):
                context = {"phase": "validate_retrieval", "specimen_index": index, "sql": raw}
                notify()
                try:
                    rendered = render(raw)
                    if not eligible(rendered):
                        stats["ineligible_queries"] += 1
                        continue
                    original, stable = _stable(connection, raw)
                    normalized, normalized_stable = _stable(connection, rendered)
                    if (
                        not stable
                        or not normalized_stable
                        or bag(original) != bag(normalized)
                        or original["column_types"] != normalized["column_types"]
                    ):
                        stats["unstable_or_changed_roundtrip"] += 1
                        logger.warning("DuckDB source unstable or changed by SQLGlot: %s", raw)
                        continue
                    retrievals.append((index, rendered))
                    tree = parse_sql(rendered).copy()
                    if isinstance(tree, exp.Select) and not tree.args.get("distinct"):
                        tree.set("distinct", exp.Distinct())
                        distinct = tree.sql(dialect="duckdb")
                        if eligible(distinct) and _stable(connection, distinct)[1]:
                            retrievals.append((index, distinct))
                except (sqlglot.errors.SqlglotError, Unsupported, ValueError, TypeError) as error:
                    stats["source_parse_rejected"] += 1
                    parse_logger.info("DuckDB source rejected: %s; %s", error, raw)
        evaluation.note("pool", retrievals)
        if not retrievals:
            stats["no_retrievals"] += 1
            logger.warning("No executable retrieval SQL for Sample%s", iteration_count)
            return [], False
        for repeat in range(single_iteration_max_repeat):
            evaluation.check_budget()
            logger.info("Start iteration%s-%s...", iteration_count, repeat)
            index, current_sql = random.choice(retrievals)
            initial_index, selected_sql = index, current_sql
            context = {
                "phase": "read_original",
                "repeat": repeat,
                "specimen_index": index,
                "sql": current_sql,
            }
            notify()
            case = core.update_specimen_query_result_with_sql(
                current_sql, samples[index], connection, "duckdb"
            )
            if not case:
                evaluation.note("add", "initial_queries_rejected")
                logger.warning("Initial query no longer executes: %s", current_sql)
                continue
            if case.result_lines > 100:
                source = exp.Subquery(this=parse_sql(current_sql).copy()).as_("duckdb_count_source")
                current_sql = (
                    exp.select(exp.Count(this=exp.Star())).from_(source).sql(dialect="duckdb")
                )
            queries = [current_sql]
            evaluation.note("begin_chain", current_sql, initial_index, repeat, selected_sql)
            for step in range(max_iterations):
                evaluation.note("begin_step", current_sql, repeat, step)
                donor_sql = None
                if evaluation.composition_enabled():
                    index, donor_sql = random.choice(retrievals)
                    context = {
                        "phase": "read_replacement",
                        "repeat": repeat,
                        "step": step,
                        "specimen_index": index,
                        "sql": donor_sql,
                    }
                    notify()
                    with evaluation.observation():
                        donor = core.update_specimen_query_result_with_sql(
                            donor_sql, samples[index], connection, "duckdb"
                        )
                    evaluation.note("source", index, donor_sql, donor)
                    if not donor:
                        evaluation.note("reject", "observation_rejected")
                        continue
                else:
                    donor = evaluation.empty_specimen()
                try:
                    next_sql, mutation = rules.transform(
                        current_sql, donor, columns, replace_prob, iter_each
                    )
                    evaluation.note("generated", next_sql)
                    if next_sql == current_sql:
                        evaluation.note("reject", "unchanged", generated_sql=next_sql)
                        stats["unchanged"] += 1
                        continue
                    if not eligible(next_sql):
                        evaluation.note("reject", "generated_ineligible", generated_sql=next_sql)
                        stats["generated_ineligible"] += 1
                        continue
                except (
                    sqlglot.errors.SqlglotError,
                    core.SQLParseSkip,
                    ValueError,
                    TypeError,
                    RecursionError,
                ) as error:
                    evaluation.note("reject", "generation_rejected", str(error))
                    stats["generation_rejected"] += 1
                    parse_logger.error("Transformation skipped for %s: %s", current_sql, error)
                    continue
                context = {
                    "phase": "plan",
                    "repeat": repeat,
                    "step": step,
                    "original_sql": current_sql,
                    "transformed_sql": next_sql,
                    "replacement_source": donor_sql,
                    "mutation": mutation,
                }
                notify()
                plan = connection.execute_query("EXPLAIN " + next_sql)
                if plan["status"] != "ok":
                    evaluation.note(
                        "reject", "plan_rejected", plan.get("error"), generated_sql=next_sql
                    )
                    stats["plan_rejected"] += 1
                    parse_logger.info(
                        "DuckDB plan rejected (%s): %s; %s",
                        plan.get("error_type"),
                        plan.get("error"),
                        next_sql,
                    )
                    continue
                logger.info(
                    "Before: %s\nAfter: %s\nReplacement source: %s",
                    current_sql,
                    next_sql,
                    donor_sql,
                )
                context["phase"] = "compare_original"
                notify()
                before, before_stable = _stable(connection, current_sql)
                context["phase"] = "compare_transformed"
                notify()
                after, after_stable = _stable(connection, next_sql)
                if any(
                    r["status"] in {"resource_limit", "unsupported_result"} for r in (before, after)
                ):
                    evaluation.note("reject", "comparison_resource_limit", generated_sql=next_sql)
                    stats["comparison_resource_limit"] += 1
                    continue
                if before["status"] != "ok" or after["status"] != "ok":
                    outcome = "same_error"
                    if before.get("error_type") != after.get("error_type"):
                        outcome = "error_mismatch"
                        report = evidence(
                            backup_dir,
                            iteration_count,
                            samples,
                            context,
                            queries,
                            original_result=before,
                            transformed_result=after,
                            runtime=engine.last_runtime,
                        )
                        mismatch_logger.error(
                            "Exception found in Sample%s. Error type mismatch!\n"
                            "First query: %s\nError (%s): %s\nSecond query: %s\nError (%s): %s",
                            iteration_count,
                            current_sql,
                            before.get("error_type"),
                            before.get("error"),
                            next_sql,
                            after.get("error_type"),
                            after.get("error"),
                        )
                        logger.info("DuckDB evidence: %s", report)
                        mismatch = True
                        stats["error_mismatches"] += 1
                    evaluation.note(
                        "result",
                        current_sql,
                        next_sql,
                        before.get("result"),
                        after.get("result"),
                        before.get(
                            "error", before.get("status") if before["status"] != "ok" else None
                        ),
                        after.get(
                            "error", after.get("status") if after["status"] != "ok" else None
                        ),
                        outcome,
                    )
                    continue
                if not before_stable or not after_stable:
                    evaluation.note("reject", "unstable_comparisons", generated_sql=next_sql)
                    stats["unstable_comparisons"] += 1
                    continue
                stats["comparisons"] += 1
                stats["mutation_" + str(mutation)] += 1
                outcome = "equivalent"
                try:
                    core.ResultValidationHelper.result_validation(
                        [comparable(row) for row in before["result"]],
                        [comparable(row) for row in after["result"]],
                        current_sql,
                        next_sql,
                        iteration_count,
                    )
                except AssertionError as error:
                    outcome = "result_mismatch"
                    mismatch_logger.error(error)
                    report = evidence(
                        backup_dir,
                        iteration_count,
                        samples,
                        context,
                        queries,
                        error,
                        original_result=before,
                        transformed_result=after,
                        runtime=engine.last_runtime,
                    )
                    logger.info("DuckDB evidence: %s", report)
                    mismatch = True
                    stats["result_mismatches"] += 1
                evaluation.note(
                    "result",
                    current_sql,
                    next_sql,
                    before["result"],
                    after["result"],
                    outcome=outcome,
                )
                queries.append(next_sql)
                current_sql = next_sql
            evaluation.note("finish_chain")
        return queries, mismatch
    except (DuckDBSessionLost, DuckDBExecutionError) as error:
        stats["abandoned"] += 1
        logger.error(
            "Abandoning DuckDB Sample%s during %s: %s", iteration_count, context["phase"], error
        )
        if getattr(error, "stderr_text", None):
            logger.error("DuckDB worker stderr: %s", error.stderr_text)
        raise
    finally:
        try:
            if connection is not None:
                connection.close()
        finally:
            engine.last_stats = dict(stats)
            core.Subquery_alias_formatter.clear()
            logger.info("reset_db")


@evaluation.instrument_run
def run_transform_chain(
    specimen_path,
    *,
    core,
    server=None,
    workdir=None,
    timeout=None,
    rounds=20,
    max_iters_one_iteration=1000,
    chain_length=20,
    replace_prob=0.5,
    iter_each=1,
    test_type="db",
    jump_path=None,
    log_dir="logs",
    backup_dir="bug_report_backup",
):
    core = _core(core)
    if any(x <= 0 for x in (rounds, max_iters_one_iteration, chain_length, iter_each)):
        raise ValueError("DuckDB iteration budgets must be positive")
    if not 0 <= replace_prob <= 1:
        raise ValueError("replace_prob must be between 0 and 1")
    output = DEFAULT_ROOT / "experiments/transformer"
    log_dir = Path(output / "logs" if os.fspath(log_dir) == "logs" else log_dir).resolve()
    backup_dir = Path(
        output / "bug_report_backup" if os.fspath(backup_dir) == "bug_report_backup" else backup_dir
    ).resolve()
    if log_dir == backup_dir or log_dir in backup_dir.parents or backup_dir in log_dir.parents:
        raise ValueError("log_dir and backup_dir must be separate, non-nested directories")
    engine = server or DuckDBEngine(
        workdir, float(os.environ.get("DUCKDB_QUERY_TIMEOUT", "5")) if timeout is None else timeout
    )
    if getattr(engine, "backend", None) != "duckdb":
        raise ValueError("server must be a DuckDBEngine")
    report = {
        "backend": "duckdb",
        "runtime": {"python_path": str(engine.python_path)},
        "specimen_path": str(specimen_path),
        "rounds": [],
        "counts": {},
    }
    total = Counter()
    backup_dir.mkdir(parents=True, exist_ok=True)
    round_limit = evaluation.configured(
        "max_rounds", None if evaluation.configured("duration_seconds", None) else rounds
    )
    round_label = round_limit if round_limit is not None else "unlimited"
    repeats = evaluation.configured("repeats_per_context", 200)
    steps = evaluation.configured("max_iterations", 5)
    print(
        f"[DuckDB] Budget: {round_label} rounds x {max_iters_one_iteration} contexts "
        f"x {repeats} repeats x {steps} transformation steps. "
        f'Report: {backup_dir / "runner.report.json"}',
        flush=True,
    )
    for round_index in range(round_limit) if round_limit is not None else itertools.count():
        evaluation.check_budget()
        sampler = core.SpecimenSampler(
            str(specimen_path), sample_size=max(200, chain_length), jump_path=jump_path
        )
        sources = {json.loads(line)["file_name"] for line in sampler.sample_pool}
        if len(sources) < chain_length:
            raise ValueError(
                f"Only {len(sources)} distinct sources for chain_length={chain_length}"
            )
        core.LoggerManager.init(str(log_dir))
        sampler_dir = log_dir / "samplers"
        sampler_dir.mkdir(parents=True, exist_ok=True)
        archive = backup_dir / f"iteration_{round_index}"
        archive.mkdir(parents=True, exist_ok=True)
        with _archive_mismatches(core, archive):
            for iteration in range(max_iters_one_iteration):
                with evaluation.measured_round((round_index, iteration), sampling_included=True):
                    chain = sampler.pick_n(chain_length)
                    sampler_path = sampler_dir / f"sampler{iteration}.txt"
                    with sampler_path.open("w", encoding="utf-8") as stream:
                        for sample in chain:
                            stream.write(
                                json.dumps(
                                    sample if isinstance(sample, dict) else sample.to_json(),
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )
                    progress = _ConsoleProgress(
                        round_index, round_label, iteration, max_iters_one_iteration, total
                    )
                    try:
                        _, mismatch = transform_one_chain(
                            chain,
                            iteration,
                            replace_prob,
                            iter_each,
                            test_type,
                            engine,
                            backup_dir=backup_dir,
                            core=core,
                            progress=progress,
                        )
                        phase = "finished"
                    except (DuckDBSessionLost, DuckDBExecutionError):
                        phase = "abandoned"
                        mismatch = False
                    progress({"phase": phase}, engine.last_stats, force=True)
                    total.update(engine.last_stats)
                    if mismatch:
                        shutil.copy2(sampler_path, archive / sampler_path.name)
                    report["counts"] = dict(total)
                    report["runtime"] = getattr(engine, "last_runtime", report["runtime"])
                    checkpoint = backup_dir / "runner.report.json.pending"
                    checkpoint.write_text(json.dumps(report, ensure_ascii=False, indent=2))
                    checkpoint.replace(backup_dir / "runner.report.json")
        report["rounds"].append({"round": round_index, "chains": max_iters_one_iteration})
    report["status"] = "complete"
    (backup_dir / "runner.report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report
