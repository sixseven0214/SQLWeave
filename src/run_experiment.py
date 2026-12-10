import argparse
import json
import os
from pathlib import Path
import signal
import tempfile

from src.evaluation_runtime import ExperimentOptions, ExperimentStop


def parser():
    result = argparse.ArgumentParser(description="Compare the results of composed SQL queries.")
    result.add_argument(
        "--db", required=True, choices=["sqlite", "mysql", "mariadb", "tidb", "duckdb"]
    )
    result.add_argument("--specimens", required=True)
    result.add_argument("--output", required=True, help="New, non-existing run directory")
    result.add_argument(
        "--workdir", help="New private scratch directory; use a short path for server sockets"
    )
    result.add_argument("--skip", default="", help="Frozen skip list; empty means no skips")
    result.add_argument(
        "--evaluate",
        action="store_true",
        help="Save manifests, counters, timings and candidate paths",
    )
    result.add_argument(
        "--record-events",
        action="store_true",
        help="Also record per-comparison events (requires --evaluate)",
    )
    result.add_argument(
        "--trace-all",
        action="store_true",
        help="Also archive non-candidate query chains (requires --evaluate)",
    )
    result.add_argument("--no-observation-timing", action="store_true")
    result.add_argument(
        "--no-query-composition", action="store_true", help="Explicit NoQueryComposition ablation"
    )
    result.add_argument("--seed", type=int)
    result.add_argument(
        "--duration-seconds", type=float, help="Cooperative wall-clock budget, not a SQL timeout"
    )
    result.add_argument("--max-contexts", type=int)
    result.add_argument("--max-rounds", type=int)
    result.add_argument(
        "--max-iterations", type=int, help="Transformation attempts per initial query; default 5"
    )
    result.add_argument(
        "--repeats-per-context", type=int, help="Initial query chains per context; default 200"
    )
    result.add_argument("--sample-count", type=int, default=20)
    result.add_argument("--contexts-per-batch", type=int, default=200)
    result.add_argument("--replace-prob", type=float, default=1)
    result.add_argument("--iter-each", type=int, default=1)
    result.add_argument("--label", default="")
    result.add_argument(
        "--engine-manifest", help="Archive the independently verified engine/build manifest"
    )
    result.add_argument("--mysql-build-dir")
    result.add_argument("--mariadb-basedir")
    result.add_argument("--tidb-binary")
    result.add_argument(
        "--duckdb-python", help="Pin Python package path before importing the DuckDB backend"
    )
    result.add_argument(
        "--duckdb-timeout", type=float, help="Existing DuckDB per-operation timeout"
    )
    return result


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if (args.record_events or args.trace_all) and not args.evaluate:
        arguments.error("--record-events/--trace-all require --evaluate")
    if args.sample_count < 1 or args.contexts_per_batch < 1 or args.iter_each < 1:
        arguments.error("sample-count, contexts-per-batch and iter-each must be positive")
    if not 0 <= args.replace_prob <= 1:
        arguments.error("replace-prob must be between 0 and 1")
    source_cwd = Path.cwd()
    corpus = Path(args.specimens).resolve(strict=True)
    skip = str(Path(args.skip).resolve(strict=True)) if args.skip else ""
    engine_manifest = (
        str(Path(args.engine_manifest).resolve(strict=True)) if args.engine_manifest else None
    )
    output = Path(args.output).resolve()
    work = Path(args.workdir).resolve() if args.workdir else output / "work"
    if args.db in {"mysql", "mariadb", "tidb"} and len(str(work).encode()) > 70:
        arguments.error(
            "Server socket paths would be too long; pass a short --workdir, e.g. /tmp/swe-job42"
        )
    if work.exists():
        arguments.error("--workdir must be a new directory")
    if work == output or work in output.parents:
        arguments.error("--workdir must not contain the output directory")
    for name in ("logs", "backup", "evaluation"):
        protected = output / name
        if work == protected or work in protected.parents or protected in work.parents:
            arguments.error("--workdir must be separate from logs, backup and evaluation")
    options = ExperimentOptions(
        output_dir=output / "evaluation" if args.evaluate else None,
        query_composition=not args.no_query_composition,
        seed=args.seed,
        duration_seconds=args.duration_seconds,
        max_contexts=args.max_contexts,
        max_rounds=args.max_rounds,
        max_iterations=args.max_iterations,
        repeats_per_context=args.repeats_per_context,
        record_events=args.record_events,
        trace_all=args.trace_all,
        measure_observations=not args.no_observation_timing,
        label=args.label,
        engine_manifest=engine_manifest,
    )
    enabled = (
        args.evaluate
        or args.no_query_composition
        or any(
            x is not None
            for x in (
                args.seed,
                args.duration_seconds,
                args.max_contexts,
                args.max_rounds,
                args.max_iterations,
                args.repeats_per_context,
            )
        )
    )
    options = options if enabled else None
    backend_options = {}
    for name in ("mysql_build_dir", "mariadb_basedir", "tidb_binary"):
        value = getattr(args, name)
        if value is not None:
            backend_options[name] = str(Path(value).resolve(strict=True))
    if args.duckdb_python:
        os.environ["DUCKDB_PYTHON"] = str(Path(args.duckdb_python).resolve(strict=True))
    from src.Transformer import run_transform_chain

    output.mkdir(parents=True, exist_ok=False)
    (work / "extractor/testdir").mkdir(parents=True)
    previous_temp = tempfile.tempdir
    previous_tmpdir = os.environ.get("TMPDIR")
    previous_pythonpath = os.environ.get("PYTHONPATH")
    previous_handlers = {}

    def stop(signum, frame):
        raise ExperimentStop("signal:" + signal.Signals(signum).name)

    try:
        os.chdir(work)
        tempfile.tempdir = str(work)
        os.environ["TMPDIR"] = str(work)
        project_root = str(Path(__file__).resolve().parents[1])
        os.environ["PYTHONPATH"] = project_root + (
            os.pathsep + previous_pythonpath if previous_pythonpath else ""
        )
        if options is not None:
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[signum] = signal.signal(signum, stop)
        result = run_transform_chain(
            str(corpus),
            db_type=args.db,
            jump_path=skip,
            chain_length=args.sample_count,
            max_iters_one_iteration=args.contexts_per_batch,
            replace_prob=args.replace_prob,
            iter_each=args.iter_each,
            log_dir=output / "logs",
            backup_dir=output / "backup",
            duckdb_workdir=work / "duckdb",
            mariadb_workdir=work / "mariadb",
            tidb_workdir=work / "tidb",
            duckdb_timeout=args.duckdb_timeout,
            experiment=options,
            **backend_options
        )
        print(json.dumps({"output": str(output), "result": result}, default=str), flush=True)
        return result
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        tempfile.tempdir = previous_temp
        if previous_tmpdir is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = previous_tmpdir
        if previous_pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = previous_pythonpath
        os.chdir(source_cwd)


if __name__ == "__main__":
    main()
