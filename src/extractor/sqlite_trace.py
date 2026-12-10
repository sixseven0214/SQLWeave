import argparse
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


TRACE_CODE = """db trace [list apply {sql {
    puts "=== SQL EXECUTED (db-test.db)==="
    puts "$sql"
    puts "==================="
}}]
"""
TRACE_TEMPLATE = """{db_name} trace [list apply {{sql {{
    puts "=== SQL EXECUTED ({db_name}-{file_name}) ==="
    puts "$sql"
    puts "==============================="
}}}}]
"""

TRACE_RESET = 'puts "=== RESET_DB ==="\n'

TRACE_COMMAND_COMPLATE = """puts "=== {cmd} ==="
"""


def important_commands_match(line) -> str:
    important_commands = ["delete_file", "copy_file", "forcedelete", "forcecopy"]
    pattern = r"^\s*({})(\s+([^;{{}}]+))".format("|".join(important_commands))
    match = re.search(pattern, line)
    if match:
        cmd = match.group(1)
        file_name = match.group(2)
        if "$" in file_name or "{" in file_name or "}" in file_name:
            return None
        return TRACE_COMMAND_COMPLATE.format(cmd=f"{cmd} {file_name.strip()}")
    return None


def instrument_test_file(path):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        lines = f.readlines()

    new_lines = []
    i = 0
    while i < len(lines):
        line = lines[i]
        new_lines.append(line)

        important_command_trace = important_commands_match(line)
        if important_command_trace:
            new_lines.append(important_command_trace)
        elif (
            re.search(r"^\s*source\s+\$testdir/tester\.tcl", line)
            or re.search(
                r"^\s*source\s\[file\sjoin\s\[file\sdirname\s\[info\sscript]]\stester\.tcl]", line
            )
        ) or re.search(r"^\s*source\s\[file\sjoin\s\$testdir\stester\.tcl]", line):
            new_lines.append("\n" + TRACE_CODE)

        elif re.search(r"^\s*reset_db\b", line):
            new_lines.append(TRACE_CODE + "\n" + TRACE_RESET)
        elif re.search(r"sqlite3\s+(db\w*)\s+(\S*)", line):
            if line.strip().startswith("catch{"):
                i += 1
                continue

            match = re.search(r"sqlite3\s+(db\w*)\s+(\S*)", line)
            db_name = match.group(1)
            file_name = match.group(2)
            if "$" in file_name or "{" in file_name or "}" in file_name:
                i += 1
                continue
            trace_code = TRACE_TEMPLATE.format(db_name=db_name, file_name=file_name)
            new_lines.append(trace_code)
        elif re.search(r"^\s*faultsim_delete_and_reopen\b", line):
            new_lines.append(TRACE_CODE + "\n" + TRACE_RESET)
        elif re.search(r"^\s*faultsim_restore_and_reopen\b", line):
            new_lines.append(TRACE_CODE)
        elif re.search(r"^\s*db_delete_and_reopen\b", line):
            new_lines.append(TRACE_CODE + "\n" + TRACE_RESET)
        elif re.search(r"^\s*db_restore_and_reopen\b", line):
            new_lines.append(TRACE_CODE)
        elif re.search(r"^\s*test_set_config_pagecache\b", line):
            new_lines.append(TRACE_CODE)
        elif re.search(r"^\s*test_restore_config_pagecache\b", line):
            new_lines.append(TRACE_CODE)
        i += 1

    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.writelines(new_lines)


def main():
    parser = argparse.ArgumentParser(description="Collect SQL traces from SQLite Tcl tests.")
    parser.add_argument("--tests", type=Path, required=True, help="SQLite source test directory")
    parser.add_argument(
        "--fixture", type=Path, required=True, help="Built SQLite testfixture executable"
    )
    parser.add_argument("--out", type=Path, required=True, help="New trace directory")
    parser.add_argument("--only", metavar="GLOB", default="*.test", help="Select test filenames")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    source = args.tests.resolve()
    fixture = args.fixture.resolve()
    output = args.out.resolve()
    if not source.is_dir() or not fixture.is_file() or args.timeout <= 0:
        parser.error("provide a test directory, a testfixture executable and a positive timeout")
    if output.is_relative_to(source):
        parser.error("place the output outside the test directory")
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="sqlweave-sqlite-") as temporary:
        suite = Path(temporary) / "test"
        shutil.copytree(source, suite)
        tests = sorted(path for path in suite.rglob(args.only) if path.suffix == ".test")
        if not tests:
            parser.error("no matching .test files")
        for test in tests:
            instrument_test_file(test)
            relative = test.relative_to(suite)
            trace = (output / relative).with_suffix(".test.out")
            trace.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=temporary) as work, trace.open("wb") as log:
                try:
                    result = subprocess.run(
                        [fixture, test],
                        cwd=work,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=args.timeout,
                    )
                    print(f"{relative}: exit {result.returncode}", flush=True)
                except subprocess.TimeoutExpired:
                    print(f"{relative}: timeout", flush=True)


if __name__ == "__main__":
    main()
