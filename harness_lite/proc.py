"""Run a child process in its own process group, with a deadline and a stop flag.

Two lessons from harness-loop are encoded here:
- a command that is killed must never be read as a success: the return code is
  taken from the process itself, and a timeout or a stop is reported as such;
- whatever the command left running (a dev server, a watcher) is killed with it,
  so no orphan outlives its turn.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass
class ProcResult:
    returncode: int
    timed_out: bool = False
    stopped: bool = False


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def kill_group(pgid: int, grace: float = 5.0) -> None:
    """SIGTERM the whole group, then SIGKILL whatever survives `grace` seconds."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not _group_alive(pgid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(
    cmd: list[str],
    cwd: str,
    output_path: str,
    timeout: float,
    stdin_text: Optional[str] = None,
    env: Optional[dict] = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> ProcResult:
    """Run `cmd`, stdout and stderr to `output_path`. Never raises on failure."""
    with open(output_path, "w", encoding="utf-8", errors="replace") as out:
        try:
            p = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
                text=True,
            )
        except OSError as e:
            out.write(f"harness-lite: cannot start {cmd[0]}: {e}\n")
            return ProcResult(returncode=127)
        if stdin_text is not None:
            try:
                p.stdin.write(stdin_text)
                p.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        deadline = time.monotonic() + timeout
        timed_out = stopped = False
        while True:
            try:
                p.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if should_stop():
                stopped = True
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
        # Kill the group in every case: on timeout/stop it ends the command,
        # on a normal exit it removes what the command left behind.
        kill_group(p.pid, grace=5.0 if (timed_out or stopped) else 1.0)
        rc = p.wait()
        if timed_out:
            out.write(f"\nharness-lite: killed after {timeout:.0f}s timeout\n")
    if timed_out or stopped:
        rc = rc if rc != 0 else -1  # a killed command is never a success
    return ProcResult(returncode=rc, timed_out=timed_out, stopped=stopped)
