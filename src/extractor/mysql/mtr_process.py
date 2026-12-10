import os
from pathlib import Path
import signal
import time


def session_process_groups(session_id):
    groups = set()
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == session_id and fields[0] != "Z":
                groups.add(int(fields[2]))
        except (OSError, ValueError, IndexError):
            continue
    return groups


def stop_process_group(proc, grace=3):
    def groups():
        if Path("/proc").exists():
            return session_process_groups(proc.pid)
        try:
            os.killpg(proc.pid, 0)
            return {proc.pid}
        except ProcessLookupError:
            return set()

    def send(sig):
        for group in groups():
            try:
                os.killpg(group, sig)
            except ProcessLookupError:
                pass

    send(signal.SIGTERM)
    deadline = time.monotonic() + grace
    while groups() and time.monotonic() < deadline:
        proc.poll()
        time.sleep(0.05)
    send(signal.SIGKILL)
    proc.wait(timeout=5)
    deadline = time.monotonic() + 5
    while groups():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"MTR session {proc.pid} did not stop; retaining vardir")
        send(signal.SIGKILL)
        time.sleep(0.05)
