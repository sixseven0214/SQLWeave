from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
import base64
import gzip
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import tarfile
import time


@dataclass(frozen=True)
class ExperimentOptions:
    output_dir: object = None
    query_composition: bool = True
    seed: object = None
    duration_seconds: object = None
    max_contexts: object = None
    max_rounds: object = None
    max_iterations: object = None
    repeats_per_context: object = None
    record_events: bool = False
    trace_all: bool = False
    measure_observations: bool = True
    label: str = ""
    engine_manifest: object = None

    def __post_init__(self):
        for name in (
            "duration_seconds",
            "max_contexts",
            "max_rounds",
            "max_iterations",
            "repeats_per_context",
        ):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or value <= 0):
                raise ValueError(f"{name} must be positive")
        for name in ("max_contexts", "max_rounds", "max_iterations", "repeats_per_context"):
            if getattr(self, name) is not None and not isinstance(getattr(self, name), int):
                raise ValueError(f"{name} must be an integer")
        if self.duration_seconds is not None and not math.isfinite(self.duration_seconds):
            raise ValueError("duration_seconds must be finite")
        if (self.record_events or self.trace_all) and self.output_dir is None:
            raise ValueError("record_events/trace_all require output_dir")


class ExperimentStop(Exception):
    pass


_active = ContextVar("sqlweave_experiment", default=None)


def current():
    return _active.get()


def composition_enabled():
    runtime = current()
    return runtime is None or runtime.options.query_composition


def recording():
    runtime = current()
    return runtime is not None and runtime.output is not None


def configured(name, fallback):
    runtime = current()
    value = getattr(runtime.options, name) if runtime is not None else None
    return fallback if value is None else value


def check_budget():
    runtime = current()
    if runtime is not None:
        runtime.check_budget()


def typed(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else {"$float": repr(value)}
    if isinstance(value, bytes):
        return {"$bytes_base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (bytearray, memoryview)):
        return {
            "$bytes_base64": base64.b64encode(bytes(value)).decode("ascii"),
            "$type": type(value).__name__,
        }
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, (datetime, date)):
        return {"$" + type(value).__name__: value.isoformat()}
    if isinstance(value, timedelta):
        return {"$timedelta": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, tuple):
        return {"$tuple": [typed(x) for x in value]}
    if isinstance(value, list):
        return [typed(x) for x in value]
    if isinstance(value, dict):
        if all(isinstance(k, str) for k in value):
            return {k: typed(v) for k, v in value.items()}
        return {"$mapping": [[typed(k), typed(v)] for k, v in value.items()]}
    if isinstance(value, Path):
        return str(value)
    return {"$type": f"{type(value).__module__}.{type(value).__qualname__}", "$repr": repr(value)}


def digest_file(path):
    path = Path(path)
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return {"path": str(path.resolve()), "bytes": path.stat().st_size, "sha256": sha.hexdigest()}


def _json(value):
    return json.dumps(typed(value), ensure_ascii=False, allow_nan=False)


def _sample(value):
    if isinstance(value, dict):
        return dict(value)
    return dict(vars(value))


class Runtime:
    def __init__(self, options, parameters):
        self.options = options
        self.output = Path(options.output_dir).resolve() if options.output_dir is not None else None
        self.parameters = parameters
        self.counts = {}
        self.context = None
        self.chain = None
        self.step = None
        self.action = None
        self.context_count = 0
        self.candidate_count = 0
        self.started = None
        self.deadline = None
        self._last_checkpoint = 0
        self.totals = {
            "round_total_seconds": 0.0,
            "observation_seconds": 0.0,
            "observation_calls": 0,
        }

    def add(self, key, amount=1):
        self.counts[key] = self.counts.get(key, 0) + amount
        if self.context is not None:
            counts = self.context["counts"]
            counts[key] = counts.get(key, 0) + amount

    def _atomic(self, relative, data, compressed=False):
        path = self.output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix(path.suffix + ".pending")
        if compressed:
            with gzip.open(pending, "wt", encoding="utf-8") as stream:
                stream.write(_json(data))
        else:
            pending.write_text(_json(data) + "\n", encoding="utf-8")
        pending.replace(path)
        return str(path.relative_to(self.output))

    def _append(self, relative, data):
        with (self.output / relative).open("a", encoding="utf-8") as stream:
            stream.write(_json(data) + "\n")

    def start(self):
        if self.output is not None:
            for name, default in (("log_dir", "logs"), ("backup_dir", "bug_report_backup")):
                path = Path(self.parameters.get(name, default)).resolve()
                if (
                    self.output == path
                    or self.output in path.parents
                    or path in self.output.parents
                ):
                    raise ValueError(
                        f"experiment output_dir and {name} must be separate, non-nested directories"
                    )
            self.output.mkdir(parents=True, exist_ok=False)
            for directory in ("contexts", "candidates", "traces"):
                (self.output / directory).mkdir()
            self._manifest()
        if self.options.seed is not None:
            random.seed(self.options.seed)
        self.started = time.perf_counter()
        self.started_utc = datetime.now(timezone.utc).isoformat()
        if self.options.duration_seconds is not None:
            self.deadline = self.started + self.options.duration_seconds
        self.event("run_started")

    def _manifest(self):
        root = Path(__file__).resolve().parents[1]
        sources = {
            str(p.relative_to(root)): digest_file(p) for p in sorted((root / "src").rglob("*.py"))
        }
        files = {}
        for name in ("specimen_path", "jump_path"):
            value = self.parameters.get(name)
            if value and Path(value).is_file():
                files[name] = digest_file(value)
                for suffix in (".provenance.jsonl", ".report.json"):
                    sidecar = Path(str(value) + suffix)
                    if sidecar.is_file():
                        files[name + suffix] = digest_file(sidecar)
        try:
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True
            ).strip()
            patch = subprocess.check_output(
                ["git", "diff", "HEAD", "--", "src"], cwd=root, stderr=subprocess.DEVNULL
            )
            (self.output / "source.patch").write_bytes(patch)
        except (OSError, subprocess.CalledProcessError):
            commit = None
        engine_manifest = None
        if self.options.engine_manifest is not None:
            engine_manifest = digest_file(self.options.engine_manifest)
            (self.output / "provided-engine-manifest").write_bytes(
                Path(self.options.engine_manifest).read_bytes()
            )
        import sqlite3
        import sqlglot

        glot_root = Path(sqlglot.__file__).resolve().parent
        glot_sources = {
            str(p.relative_to(glot_root)): digest_file(p) for p in sorted(glot_root.rglob("*.py"))
        }
        with tarfile.open(
            self.output / "source_snapshot.tar.gz", "w:gz", compresslevel=1
        ) as archive:
            for relative in sources:
                archive.add(root / relative, arcname=relative)
            for relative in glot_sources:
                archive.add(glot_root / relative, arcname="sqlglot/" + relative)
        self._atomic(
            "run_manifest.json",
            {
                "schema_version": 1,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "parameters": self.parameters,
                "options": asdict(self.options),
                "argv": sys.argv,
                "cwd": str(Path.cwd()),
                "python": sys.version,
                "executable": sys.executable,
                "platform": platform.platform(),
                "cpu_affinity": (
                    sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
                ),
                "sqlite_python_version": sqlite3.sqlite_version,
                "sqlglot_version": sqlglot.__version__,
                "sqlglot_path": sqlglot.__file__,
                "sqlglot_source_files": glot_sources,
                "git_commit": commit,
                "source_files": sources,
                "inputs": files,
                "provided_engine_manifest": engine_manifest,
                "identity_note": "No additional database queries; runtime identity is recorded when already available.",
                "comparison_note": "Candidates and SQL fingerprints are not deduplicated DBMS defects.",
                "budget_note": "Cooperative deadline checked between operations; not a hard SQL timeout.",
            },
        )

    def check_budget(self):
        if self.deadline is not None and time.perf_counter() >= self.deadline:
            raise ExperimentStop("duration_seconds")

    def event(self, kind, **data):
        if self.output is not None and self.options.record_events:
            self._append(
                "events.jsonl",
                {
                    "event": kind,
                    "elapsed_seconds": (
                        0.0 if self.started is None else time.perf_counter() - self.started
                    ),
                    "utc": datetime.now(timezone.utc).isoformat(),
                    "context_id": self.context["id"] if self.context else None,
                    **data,
                },
            )

    def checkpoint(self, force=False, **data):
        if self.output is None:
            return
        now = time.perf_counter()
        if not force and now - self._last_checkpoint < 10:
            return
        self._last_checkpoint = now
        self._atomic(
            "activity.json",
            {
                "elapsed_seconds": now - self.started,
                "started_utc": self.started_utc,
                "counts": self.counts,
                "totals": self.totals,
                "contexts_started": self.context_count,
                "current_context": self.context["id"] if self.context else None,
                "mode": "full" if self.options.query_composition else "no_query_composition",
                **data,
            },
        )

    @contextmanager
    def round(self, iteration=None, sampling_included=False):
        if self.context is not None:
            yield
            return
        self.check_budget()
        if (
            self.options.max_contexts is not None
            and self.context_count >= self.options.max_contexts
        ):
            raise ExperimentStop("max_contexts")
        ident = f"context-{self.context_count:06d}"
        self.context_count += 1
        self.context = {
            "id": ident,
            "iteration": iteration,
            "counts": {},
            "observation_seconds": 0.0,
            "observation_calls": 0,
            "sampling_included": sampling_included,
        }
        started = time.perf_counter()
        error = None
        self.event("context_started")
        try:
            yield
        except BaseException as exc:
            error = {"type": type(exc).__name__, "message": str(exc)}
            if not isinstance(exc, ExperimentStop):
                self.failure(error)
            raise
        finally:
            elapsed = time.perf_counter() - started
            row = dict(self.context, round_total_seconds=elapsed, error=error)
            row["observation_timing_enabled"] = self.options.measure_observations
            self.totals["round_total_seconds"] += elapsed
            if self.output is not None:
                self._append("timings.jsonl", row)
            self.event("context_finished", timing=row)
            self.context = self.chain = self.step = self.action = None
            self.checkpoint()

    def samples(self, specimens, backend, runtime_identity=None):
        if self.output is None or self.context is None:
            return
        data = [_sample(s) for s in specimens]
        backend = self.parameters.get("db_type", backend)
        ids = [hashlib.sha256(_json(s).encode()).hexdigest() for s in data]
        path = self._atomic(
            f"contexts/{self.context['id']}.json.gz",
            {
                "backend": backend,
                "samples": data,
                "sample_ids": ids,
                "initialization_order": "sample order, then statement order; retained verbatim",
                "runtime_identity": runtime_identity,
            },
            compressed=True,
        )
        self.context.update(samples_path=path, sample_ids=ids, backend=backend)

    def begin_chain(self, sql, sample_index, repeat, selected_sql=None):
        if self.output is not None:
            self.chain = {
                "initial_query": sql,
                "selected_query": selected_sql or sql,
                "initial_sample_index": sample_index,
                "repeat": repeat,
                "steps": [],
            }
        self.add("initial_query_chains")
        self.event("initial_query_selected", sql=sql, sample_index=sample_index, repeat=repeat)

    def begin_step(self, sql, repeat, step):
        self.check_budget()
        self.add("transformation_attempts")
        if self.output is not None:
            self.step = {"before": sql, "repeat": repeat, "step": step, "actions": []}
            self.action = None
            if self.chain is not None:
                self.chain["steps"].append(self.step)

    def source(self, index, sql, sample):
        if self.output is not None and self.step is not None:
            self.step["additional_query"] = {
                "sample_index": index,
                "sql": sql,
                "observed_cardinality": getattr(sample, "result_lines", None),
                "observed_columns": getattr(sample, "column_names", None),
                "observed_types": getattr(sample, "result_types", None),
                "observed_values": getattr(sample, "retrieve_result", None),
                "values_note": "Matches existing bounded result storage, not an offline expected result.",
            }

    def generated(self, sql):
        if self.step is not None:
            self.step["generated_sql"] = sql
            self.event("query_generated", step=self.step)

    def schema(self, columns):
        if self.output is not None and self.context is not None:
            self.context["schema_path"] = self._atomic(
                f"contexts/{self.context['id']}-schema.json.gz", columns, compressed=True
            )

    def pool(self, queries):
        self.add("query_pool_entries", len(queries))
        if not queries:
            self.add("empty_query_pools")
        if self.output is not None and self.context is not None:
            self.context["query_pool_size"] = len(queries)
            self.context["query_pool_path"] = self._atomic(
                f"contexts/{self.context['id']}-queries.json.gz",
                [{"sample_index": index, "sql": sql} for index, sql in queries],
                compressed=True,
            )

    def reject(self, reason, error=None, **details):
        self.add(reason)
        if self.step is not None:
            self.step.update(outcome="not_compared", rejection=reason, error=error, **details)

    def failure(self, error):
        if self.context is None or self.context.get("failure_recorded"):
            return
        self.context["failure_recorded"] = True
        self.add("execution_failures")
        self.context["execution_error"] = str(error)

    def setup_result(self, sample_index, statement_index, result):
        self.add("setup_statements")
        if isinstance(result, dict) and result.get("status") != "ok":
            self.add("setup_errors")
            if self.output is not None and self.context is not None:
                self.context.setdefault("setup_errors", []).append(
                    {
                        "sample_index": sample_index,
                        "statement_index": statement_index,
                        "result": result,
                    }
                )

    def result(
        self,
        before_sql,
        after_sql,
        before_rows=None,
        after_rows=None,
        before_error=None,
        after_error=None,
        outcome="equivalent",
    ):
        self.add("comparison_attempts")
        success = before_error is None and after_error is None
        if success:
            self.add("successful_comparisons")
        if before_sql != after_sql:
            self.add("changed_comparisons" if success else "changed_error_comparisons")
        else:
            self.add("unchanged_comparisons")
        self.add(outcome)
        if self.step is not None:
            for action in self.step["actions"]:
                self.add("strategy_comparisons." + action["mutation"])
        record = {
            "before_sha256": hashlib.sha256(before_sql.encode()).hexdigest(),
            "after_sha256": hashlib.sha256(after_sql.encode()).hexdigest(),
            "outcome": outcome,
            "before_error": before_error,
            "after_error": after_error,
            "before_rows": len(before_rows) if before_rows is not None else None,
            "after_rows": len(after_rows) if after_rows is not None else None,
        }
        if self.step is not None:
            self.step.update(after=after_sql, comparison=record)
        if outcome in {"result_mismatch", "error_mismatch"} and self.output is not None:
            self.candidate(
                outcome,
                original_result=before_rows,
                transformed_result=after_rows,
                original_error=before_error,
                transformed_error=after_error,
            )
        self.event("comparison", **record)
        self.checkpoint()

    def candidate(self, kind, **details):
        self.candidate_count += 1
        ident = f"candidate-{self.candidate_count:06d}"
        detected_seconds = time.perf_counter() - self.started
        detected_utc = datetime.now(timezone.utc).isoformat()
        path = self._atomic(
            f"candidates/{ident}.json.gz",
            {
                "kind": kind,
                "validation_status": "unvalidated; not a unique defect",
                "elapsed_seconds": detected_seconds,
                "utc": detected_utc,
                "context": self.context,
                "query_chain": self.chain,
                **details,
            },
            compressed=True,
        )
        self._append(
            "candidates.jsonl",
            {
                "id": ident,
                "kind": kind,
                "elapsed_seconds": detected_seconds,
                "utc": detected_utc,
                "context_id": self.context["id"] if self.context else None,
                "evidence": path,
            },
        )

    def finish_chain(self):
        if self.output is not None and self.options.trace_all and self.chain is not None:
            context = self.context["id"]
            repeat = self.chain["repeat"]
            self._atomic(
                f"traces/{context}-query-{repeat:06d}.json.gz", self.chain, compressed=True
            )
        self.chain = self.step = self.action = None

    def finish(self, status, error=None):
        self.event("run_finished", status=status, error=error)
        self.checkpoint(force=True, status=status, error=error)
        if self.output is not None:
            self._atomic(
                "summary.json",
                {
                    "status": status,
                    "error": error,
                    "started_utc": self.started_utc,
                    "elapsed_seconds": time.perf_counter() - self.started,
                    "counts": self.counts,
                    "totals": self.totals,
                    "contexts_started": self.context_count,
                    "candidate_files": self.candidate_count,
                    "observation_timing_enabled": self.options.measure_observations,
                    "observation_fraction": (
                        self.totals["observation_seconds"] / self.totals["round_total_seconds"]
                        if self.options.measure_observations and self.totals["round_total_seconds"]
                        else None
                    ),
                },
            )


def _decorate(kind):
    def decorate(fn):
        signature = inspect.signature(fn)

        @wraps(fn)
        def wrapped(*args, **kwargs):
            runtime = current()
            options = kwargs.get("experiment")
            if runtime is None and options is None:
                return fn(*args, **kwargs)
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            owner = runtime is None
            token = None
            if owner:
                if not isinstance(options, ExperimentOptions):
                    raise TypeError("experiment must be ExperimentOptions or None")
                parameters = {
                    k: v
                    for k, v in bound.arguments.items()
                    if k not in {"experiment", "server", "core"}
                }
                runtime = Runtime(options, parameters)
                runtime.start()
                token = _active.set(runtime)
            status, error = "complete", None
            try:
                if kind == "chain":
                    with runtime.round(bound.arguments.get("iteration_count")):
                        return fn(*args, **kwargs)
                return fn(*args, **kwargs)
            except ExperimentStop as exc:
                status = "stopped:" + str(exc)
                if not owner:
                    raise
                return {"status": status, "counts": dict(runtime.counts)}
            except BaseException as exc:
                status, error = "failed", {"type": type(exc).__name__, "message": str(exc)}
                if kind == "chain":
                    runtime.failure(error)
                raise
            finally:
                if owner:
                    try:
                        runtime.finish(status, error)
                    finally:
                        _active.reset(token)

        return wrapped

    return decorate


instrument_run = _decorate("run")
instrument_chain = _decorate("chain")


@contextmanager
def measured_round(iteration=None, sampling_included=False):
    runtime = current()
    if runtime is None:
        yield
    else:
        with runtime.round(iteration, sampling_included):
            yield


@contextmanager
def observation():
    runtime = current()
    if runtime is None or runtime.output is None:
        yield
        return
    started = time.perf_counter() if runtime.options.measure_observations else None
    runtime.totals["observation_calls"] += 1
    if runtime.context is not None:
        runtime.context["observation_calls"] += 1
    try:
        yield
    finally:
        if started is not None:
            seconds = time.perf_counter() - started
            runtime.totals["observation_seconds"] += seconds
            if runtime.context is not None:
                runtime.context["observation_seconds"] += seconds


def note(method, *args, **kwargs):
    runtime = current()
    if runtime is not None:
        return getattr(runtime, method)(*args, **kwargs)


def note_action(mutation, node=None, use_cte=False):
    runtime = current()
    if runtime is None or runtime.output is None or runtime.step is None:
        return
    path = []
    current_node = node
    while current_node is not None and getattr(current_node, "parent", None) is not None:
        path.append([current_node.arg_key, current_node.index])
        current_node = current_node.parent
    granularity = (
        "Value"
        if mutation == "int_literal"
        else (
            "Column"
            if mutation.startswith("columns_")
            else (
                "Query"
                if mutation in {"distinct_to_set_operation", "select_without_union", "from_clause"}
                else "Expression"
            )
        )
    )
    runtime.action = {
        "mutation": mutation,
        "granularity": granularity,
        "node_path": list(reversed(path)),
        "cte_requested": use_cte,
    }
    runtime.add("strategy_attempts." + mutation)
    runtime.step["actions"].append(runtime.action)


def note_strategy(strategy):
    runtime = current()
    if runtime is not None and runtime.action is not None:
        runtime.action["strategy"] = getattr(strategy, "name", str(strategy))


def note_bindings(replacer):
    runtime = current()
    if runtime is not None and runtime.action is not None:
        runtime.action["visible_columns"] = list(getattr(replacer, "avaliable_columns", []))


def note_ctes(ctes):
    runtime = current()
    if runtime is not None and runtime.action is not None:
        runtime.action["attached_ctes"] = [
            {"name": c.alias, "materialized": c.args.get("materialized")} for c in ctes or []
        ]


def empty_specimen():
    from src.extractor.specimen import Specimen

    return Specimen({"data_modify": [], "data_retrieve": "SELECT 1", "data_retrieve_list": []})


def local_replacement(replacer, target_value, strategy):
    from sqlglot import exp

    replacer.use_cte = False

    def predicate(truth):
        term = exp.Paren(this=replacer.get_random_exp())
        if truth:
            return exp.Paren(
                this=exp.Or(
                    this=exp.Or(this=term.copy(), expression=exp.Not(this=term.copy())),
                    expression=exp.Is(this=term.copy(), expression=exp.Null()),
                )
            )
        return exp.Paren(
            this=exp.And(
                this=exp.And(this=term.copy(), expression=exp.Not(this=term.copy())),
                expression=exp.Not(this=exp.Is(this=term.copy(), expression=exp.Null())),
            )
        )

    name = getattr(strategy, "name", "LOGIC_AND")
    if name == "LOGIC_REDUNDANT":
        if replacer.db_type in {"mysql", "duckdb"}:
            return exp.Case(
                ifs=[exp.If(this=predicate(True), true=target_value.copy())],
                default=target_value.copy(),
            )
        if random.choice([True, False]):
            return exp.Case(
                ifs=[exp.If(this=predicate(True), true=target_value.copy())],
                default=replacer.get_random_exp(),
            )
        return exp.Case(
            ifs=[exp.If(this=predicate(False), true=replacer.get_random_exp())],
            default=target_value.copy(),
        )
    truth = name != "LOGIC_OR"
    condition = predicate(truth)
    return (
        condition
        if target_value is None
        else (exp.And if truth else exp.Or)(this=target_value.copy(), expression=condition)
    )
