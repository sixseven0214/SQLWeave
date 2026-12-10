import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .mtr_process import stop_process_group


ENABLE_RESULTS = re.compile(rb"^\s*(?:--\s*)?enable_result_log\b", re.IGNORECASE)


def prepare_suite(source, root):
    suite = root / "mysql-test"
    shutil.copytree(source, suite, ignore=shutil.ignore_patterns("var", "var-*"))
    for sibling in source.parent.iterdir():
        if sibling != source and sibling.name != suite.name:
            (root / sibling.name).symlink_to(sibling, target_is_directory=sibling.is_dir())
    for path in suite.rglob("*"):
        if path.suffix not in {".test", ".inc"} or not path.is_file():
            continue
        lines = path.read_bytes().splitlines(keepends=True)
        with path.open("wb") as stream:
            if path.suffix == ".test":
                stream.write(b"--disable_result_log\n\n")
            stream.writelines(line for line in lines if not ENABLE_RESULTS.match(line))
    return suite


def collect(suite, build, test, output, timeout):
    result = suite / "r" / (test + ".result")
    result.unlink(missing_ok=True)
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="sqlweave-mtr-") as data:
        command = [
            "perl",
            str(suite / "mysql-test-run.pl"),
            "--parallel=1",
            "--retry=0",
            "--record",
            f"--vardir={data}",
            test,
        ]
        with (output / "mtr.log").open("wb") as log:
            process = subprocess.Popen(
                command,
                cwd=suite,
                stdout=log,
                stderr=subprocess.STDOUT,
                env={**os.environ, "MTR_BINDIR": str(build)},
                start_new_session=True,
            )
            try:
                outcome = f"exit {process.wait(timeout=timeout)}"
            except subprocess.TimeoutExpired:
                outcome = "timeout"
            finally:
                stop_process_group(process)
    if result.is_file():
        shutil.copyfile(result, output / "result.sql")
    print(f"{test}: {outcome}, {'collected' if result.is_file() else 'no result'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Collect MySQL main-suite statements with MTR.")
    parser.add_argument("--tests", type=Path, required=True, help="Source mysql-test directory")
    parser.add_argument(
        "--build", type=Path, required=True, help="MySQL build or installation directory"
    )
    parser.add_argument("--out", type=Path, required=True, help="New trace directory")
    parser.add_argument("--only", nargs="+", help="Main-suite test names")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    source = args.tests.resolve()
    build = args.build.resolve()
    if not (source / "t").is_dir() or not (source / "mysql-test-run.pl").is_file():
        parser.error("--tests must contain t/ and mysql-test-run.pl")
    if not build.is_dir() or args.timeout <= 0:
        parser.error("provide a build directory and a positive timeout")
    names = sorted(path.stem for path in (source / "t").glob("*.test"))
    tests = args.only or names
    if not tests or set(tests).difference(names):
        parser.error("select existing main-suite tests")
    output = args.out.resolve()
    if output.is_relative_to(source):
        parser.error("place the output outside the source test directory")
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="sqlweave-source-") as temporary:
        suite = prepare_suite(source, Path(temporary))
        for test in tests:
            collect(suite, build, test, output / test, args.timeout)


if __name__ == "__main__":
    main()
