"""Inspect which local process listens on a TCP port (never kills anything).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass

@dataclass(frozen=True)
class Listener:
    """One process found listening on a port.

    Attributes:
        name: Process (command) name; ``"?"`` when the tool hides it.
        pid: Process id, or ``None`` when unknown (e.g. ss without privileges).
    """

    name: str
    pid: int | None

    def describe(self) -> str:
        """Return ``name(pid)`` text used in user-facing messages."""
        return f"{self.name}({self.pid})" if self.pid is not None else self.name


class PortCheckError(RuntimeError):
    """Raised when neither ``lsof`` nor ``ss`` can answer the question."""


def _run(arguments: list[str]) -> subprocess.CompletedProcess:
    """Run a read-only inspection command with a short timeout.

    Raises:
        PortCheckError: The executable cannot start or does not finish in 10 s.
    """
    try:
        return subprocess.run(arguments, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PortCheckError("port inspection command failed") from exc


def _parse_lsof(output: str) -> list[Listener]:
    """Parse ``lsof -F pc`` output (``p<pid>`` then ``c<command>`` per process)."""
    found: list[Listener] = []
    pid: int | None = None
    for line in output.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("c") and pid is not None:
            found.append(Listener(line[1:] or "?", pid))
            pid = None
    return found


def _parse_ss(output: str, port: int) -> list[Listener]:
    """Parse ``ss -ltnp`` lines whose local address ends with ``:<port>``."""
    found: list[Listener] = []
    for line in output.splitlines():
        columns = line.split()
        if len(columns) < 5 or not columns[3].endswith(f":{port}"):
            continue
        users = re.search(r'\(\("([^"]+)",pid=(\d+)', line)
        found.append(Listener(users.group(1), int(users.group(2))) if users else Listener("?", None))
    return found


def listeners(port: int) -> list[Listener]:
    """Return processes listening on TCP ``port`` (empty list means free).

    Uses ``lsof -nP -iTCP:<port> -sTCP:LISTEN`` and falls back to ``ss -ltnp``
    when ``lsof`` is not installed (Linux). Only inspects; never signals a process.

    Args:
        port: TCP port to inspect.

    Raises:
        PortCheckError: Neither ``lsof`` nor ``ss`` is available or usable.
    """
    if shutil.which("lsof"):
        result = _run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-F", "pc"])
        # lsof exits 1 with empty output when nothing matches; that is "free".
        if result.returncode in (0, 1):
            return _parse_lsof(result.stdout)
    if shutil.which("ss"):
        result = _run(["ss", "-ltnp"])
        if result.returncode == 0:
            return _parse_ss(result.stdout, port)
    raise PortCheckError("neither lsof nor ss is available to inspect the port")


def is_listening(port: int) -> bool:
    """Return True when any process listens on ``port``."""
    return bool(listeners(port))
