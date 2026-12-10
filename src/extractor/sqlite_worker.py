from collections import Counter
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from src.extractor.sqlite_extraction import Options, extract_file


def extract_bounded(path, options, *, max_input_mb=32, file_timeout=120):
    path = Path(path).resolve()
    started = time.monotonic()
    size = path.stat().st_size
    metadata = {"input_bytes": size}
    if max_input_mb and size > max_input_mb * 1024 * 1024:
        return dict(
            metadata,
            status="SKIPPED_LARGE",
            samples=[],
            stats={},
            reason=f"input exceeds {max_input_mb:g} MiB",
            elapsed_seconds=0,
        )
    with tempfile.TemporaryDirectory(prefix="sqlite_extract_") as tmp:
        result = Path(tmp) / "result.json"
        log = Path(tmp) / "worker.log"
        command = [
            sys.executable,
            "-m",
            "src.extractor.sqlite_worker",
            str(path),
            str(result),
            json.dumps(asdict(options)),
        ]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        with log.open("wb") as output:
            proc = subprocess.Popen(
                command,
                cwd=Path(__file__).resolve().parents[2],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                proc.wait(timeout=file_timeout if file_timeout else None)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return dict(
                    metadata,
                    status="TIMEOUT",
                    samples=[],
                    stats={},
                    reason=f"file exceeded {file_timeout:g} seconds",
                    elapsed_seconds=time.monotonic() - started,
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if proc.returncode != 0 or not result.exists():
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 4096))
                detail = stream.read().decode("utf-8", errors="replace")
            return dict(
                metadata,
                status="FAILED",
                samples=[],
                stats={},
                reason=f"worker exited {proc.returncode}: {detail}",
                elapsed_seconds=time.monotonic() - started,
            )
        payload = json.loads(result.read_text(encoding="utf-8"))
        payload.update(metadata, elapsed_seconds=time.monotonic() - started)
        return payload


def main():
    path, result_path, options_json = sys.argv[1:]
    stats = Counter()
    samples = extract_file(path, options=Options(**json.loads(options_json)), stats=stats)
    result = {
        "status": "OK" if samples else "NO_SAMPLES",
        "samples": [sample.to_json() for sample in samples],
        "stats": dict(stats),
    }
    Path(result_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
