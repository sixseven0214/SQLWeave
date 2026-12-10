import argparse
import base64
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import shutil


def parse_args():
    parser = argparse.ArgumentParser(description="Extract test specimens from files.")

    parser.add_argument("--src", dest="SRC", required=True, help="Source folder path.")

    parser.add_argument(
        "--dest",
        dest="DEST",
        default="./specimens.jsonl",
        help="(jsonl)filename to store the extracted specimens.",
    )

    parser.add_argument(
        "--backup",
        dest="OLD_BACKUP",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Back up an existing output file before replacing it",
    )
    parser.add_argument("--timeout", type=float, default=2.0, help="Seconds per SQLite statement")
    parser.add_argument(
        "--max-rows", type=int, default=10000, help="Maximum rows validated per query"
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=0,
        help="Optional sample count ceiling per file; disabled by default",
    )
    parser.add_argument(
        "--max-queries",
        type=int,
        default=64,
        help="Diverse queries retained per sample; 0 disables the limit",
    )
    parser.add_argument(
        "--max-output-mb",
        type=float,
        default=2.0,
        help="Per-file serialized output budget in MiB; 0 disables",
    )
    parser.add_argument(
        "--max-input-mb",
        type=float,
        default=32,
        help="Skip logs above this size in MiB; 0 disables",
    )
    parser.add_argument(
        "--file-timeout",
        type=float,
        default=120,
        help="Hard per-file deadline in seconds, including parsing and verification; 0 disables",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Append to existing output and report instead of overwriting",
    )
    parser.add_argument(
        "--start-after",
        help="Continue after this exact, unique source filename (usually with --append)",
    )
    args = parser.parse_args()
    if (
        not math.isfinite(args.timeout)
        or not math.isfinite(args.max_output_mb)
        or args.timeout <= 0
        or args.max_rows <= 0
        or args.max_samples < 0
        or args.max_queries < 0
        or args.max_output_mb < 0
    ):
        parser.error(
            "timeout/max-rows must be positive; retention limits must be finite and nonnegative"
        )

    if (
        not math.isfinite(args.max_input_mb)
        or args.max_input_mb < 0
        or not math.isfinite(args.file_timeout)
        or args.file_timeout < 0
    ):
        parser.error("max-input-mb and file-timeout must be finite and nonnegative")
    if args.append and not Path(args.DEST).is_file():
        parser.error("--append requires an existing output file")
    if not os.path.exists(args.SRC):
        print("Source test file doesn't exist.")
        parser.print_help()
        exit(1)
    return args


def bytes_to_base64(obj):
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode("utf-8")
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def main():
    from collections import Counter
    from src.extractor.sqlite_extraction import Options
    from src.extractor.sqlite_worker import extract_bounded

    args = parse_args()
    byte_budget = max(1, int(args.max_output_mb * 1024 * 1024)) if args.max_output_mb else 0
    options = Options(args.timeout, args.max_rows, args.max_samples, args.max_queries, byte_budget)
    dest = Path(args.DEST).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = Path(args.SRC)
    files = [source] if source.is_file() else sorted(source.rglob("*.out"))
    if not files:
        raise ValueError(f"No SQLite trace files found in {source}")
    if args.start_after:
        matches = [i for i, file in enumerate(files) if file.name == args.start_after]
        if len(matches) != 1:
            raise ValueError("--start-after must match exactly one existing source filename")
        files = files[matches[0] + 1 :]
    if dest.exists() and args.OLD_BACKUP and not args.append:
        backup = dest.with_name(dest.name + datetime.now().strftime(".bak_%Y%m%d_%H%M%S"))
        shutil.copy2(dest, backup)
    report_path = dest.with_name(dest.name + ".report.jsonl")
    totals = Counter()
    mode = "a" if args.append else "w"
    with dest.open(mode, encoding="utf-8") as output, report_path.open(
        mode, encoding="utf-8"
    ) as report:
        for file in files:
            stats = Counter()
            record = {"file_name": file.name, "source": str(file)}
            try:
                print(f"[RUN] {file.name}", flush=True)
                result = extract_bounded(
                    file, options, max_input_mb=args.max_input_mb, file_timeout=args.file_timeout
                )
                stats.update(result.pop("stats"))
                specimens = result.pop("samples")
                record.update(result)
                for obj in specimens:
                    obj["file_name"] = file.name
                    output.write(
                        json.dumps(obj, ensure_ascii=False, default=bytes_to_base64) + "\n"
                    )
                output.flush()
            except Exception as exc:
                record.update(status="FAILED", error=str(exc))
                stats["failed_files"] += 1
                logging.getLogger(__name__).exception("Extraction failed: %s", file)
            record["stats"] = dict(stats)
            report.write(json.dumps(record, ensure_ascii=False) + "\n")
            report.flush()
            totals.update(stats)
            print(
                f"[{record['status']}] {file.name}: {stats['samples']} samples, {stats['queries']} queries"
                + (f"; {record['reason']}" if record.get("reason") else ""),
                flush=True,
            )
    print(f"Total: {totals['samples']} samples, {totals['queries']} queries; report={report_path}")


if __name__ == "__main__":
    main()
