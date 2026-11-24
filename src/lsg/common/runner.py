from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: int
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.returncode == 0 and not self.error


def run_command(argv: Sequence[str], timeout: float = 3.0) -> CommandResult:
    if not argv:
        raise ValueError("argv must be a non-empty sequence")
    args = tuple(str(a) for a in argv)
    start = time.monotonic()
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout)
        elapsed = int((time.monotonic() - start) * 1000)
        return CommandResult(
            argv=args,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            duration_ms=elapsed,
        )
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                stdout, stderr = proc.communicate(timeout=1.0)
            except Exception:
                stdout, stderr = "", ""
        else:
            stdout, stderr = "", ""
        elapsed = int((time.monotonic() - start) * 1000)
        return CommandResult(
            argv=args,
            returncode=None,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            duration_ms=elapsed,
            error=f"command timed out after {timeout}s",
        )
    except OSError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        return CommandResult(
            argv=args,
            returncode=None,
            stdout="",
            stderr="",
            timed_out=False,
            duration_ms=elapsed,
            error=str(exc),
        )
