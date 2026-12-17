"""Run the project's own checks: the test suite, the test count, the acceptance suite."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from . import proc


@dataclass
class TestRun:
    green: bool
    flaky: bool
    tail: str
    stopped: bool = False


def _tail(path: str, n: int = 4000) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()[-n:]


def run_suite(cmd: str, cwd: str, log_path: str, timeout: int, retries: int,
              should_stop: Callable[[], bool]) -> TestRun:
    """Green only on a real exit code 0. A red run is replayed `retries` times;
    green on a replay is reported as flaky."""
    for attempt in range(retries + 1):
        r = proc.run(["bash", "-c", cmd], cwd, log_path, timeout, should_stop=should_stop)
        if r.stopped:
            return TestRun(False, False, _tail(log_path), stopped=True)
        if r.returncode == 0 and not r.timed_out:
            return TestRun(True, attempt > 0, _tail(log_path))
    return TestRun(False, False, _tail(log_path))


def list_tests(cmd: str, pattern: str, cwd: str, log_path: str, timeout: int) -> list[str] | None:
    """The output lines of `cmd` matching `pattern` (one per test); None if `cmd` failed.
    Names, not just a count: deleting one test while adding another is still seen."""
    r = proc.run(["bash", "-c", cmd], cwd, log_path, timeout)
    if r.returncode != 0:
        return None
    rx = re.compile(pattern)
    with open(log_path, encoding="utf-8", errors="replace") as f:
        return sorted({line.strip() for line in f if rx.search(line)})
