"""Incremental reader of the gateway request logs for the health monitor.

The gateway callback appends one JSON line per attempt to
``<gateway>/logs/requests-YYYYMMDD.jsonl`` (UTC day). This reader remembers where it
stopped in ``run/health-cursor.json`` as ``{"file": "<name>", "offset": <bytes>}``:

* **Day change**: the file name is part of the cursor. The old file is read to its end,
  then the next newer file is read from its first byte.
* **Lost or unreadable cursor** (first start, file deleted, damaged): start at the
  *end* of the newest file -- history is never replayed. If no log file exists yet the
  cursor is empty and the first file that appears is read from its beginning.
* **Partial last line** (writer in the middle of a line): left for the next call; only
  complete lines are consumed. Damaged lines are skipped.
* **Shrunk file** (deleted and recreated, ``size < offset``): read again from byte 0.
* A cursor file that no longer exists (14-day pruning): continue with the next newer file.

Two-step use so a crash never loses rows: :meth:`LogTail.read` returns rows and keeps
the new position pending; :meth:`LogTail.commit` persists it after the rows were applied.
Replaying a row twice is harmless (the health merge rule is by observation time).
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from . import store

LOGGER = logging.getLogger("unione.logtail")

CURSOR_FILE = "health-cursor.json"
FILE_PATTERN = re.compile(r"^requests-(\d{8})\.jsonl$")
MAX_READ_BYTES = 8 * 1024 * 1024  # per call; a long backlog is simply consumed over several calls


class LogTail:
    """Cursor-based reader of ``requests-*.jsonl`` (one instance per monitor)."""

    def __init__(self, home: str | os.PathLike[str] | None = None, log_dir: str | os.PathLike[str] | None = None) -> None:
        """Create the reader.

        Args:
            home: UniOne data root; the cursor lives in ``<home>/run/health-cursor.json``.
            log_dir: Directory holding the request logs (default ``<home>/gateway/logs``).
        """
        self._home = store.home_path(home)
        self._dir = Path(log_dir) if log_dir is not None else self._home / "gateway" / "logs"
        self._pending: dict | None = None

    # ---- cursor ---------------------------------------------------------------
    def _load_cursor(self) -> dict | None:
        """Return the stored cursor, or ``None`` when absent / damaged (= lost)."""
        try:
            value = store.read_runtime(CURSOR_FILE, None, home=self._home)
        except store.StorageError:
            return None
        if (isinstance(value, dict) and isinstance(value.get("file"), str)
                and type(value.get("offset")) is int and value["offset"] >= 0):
            return {"file": value["file"], "offset": value["offset"]}
        return None

    def discard(self) -> None:
        """Forget the pending position: the next :meth:`read` starts again at the committed one."""
        self._pending = None

    def commit(self) -> None:
        """Persist the position reached by the last :meth:`read` (no-op when nothing is pending)."""
        if self._pending is None:
            return
        try:
            store.write_runtime(CURSOR_FILE, self._pending, home=self._home)
            self._pending = None
        except store.StorageError as exc:
            LOGGER.warning("cannot save the log cursor: %s", type(exc).__name__)

    # ---- reading --------------------------------------------------------------
    def _files(self) -> list[str]:
        """Names of ``requests-YYYYMMDD.jsonl`` files, oldest first (the date sorts as text)."""
        try:
            return sorted(name for name in os.listdir(self._dir) if FILE_PATTERN.match(name))
        except FileNotFoundError:
            return []

    def read(self) -> list[dict]:
        """Return the log rows written since the last committed position.

        Returns:
            Parsed rows (dicts) in file order; empty when nothing is new. Lines that are
            not JSON objects are skipped.

        Raises:
            OSError: A log file exists but cannot be read; the caller warns and retries
                (the position is unchanged).
        """
        files = self._files()
        cursor = self._pending or self._load_cursor()
        if cursor is None:
            # Lost cursor: do not replay history, continue from the end of the newest file.
            if files:
                size = (self._dir / files[-1]).stat().st_size
                self._pending = {"file": files[-1], "offset": size}
            else:
                self._pending = {"file": "", "offset": 0}
            return []
        name, offset = cursor["file"], cursor["offset"]
        rows: list[dict] = []
        budget = MAX_READ_BYTES
        while True:
            if name in files:
                chunk, offset = self._read_file(name, offset, budget)
                budget -= len(chunk)
                rows.extend(self._parse(chunk))
            newer = [f for f in files if f > name]
            finished = name not in files or budget <= 0 or self._at_end(name, offset)
            if budget <= 0 or not newer or not finished:
                break
            # Old file fully read (or gone): continue with the next newer file from byte 0.
            name, offset = newer[0], 0
        self._pending = {"file": name, "offset": offset}
        return rows

    def _at_end(self, name: str, offset: int) -> bool:
        """Whether ``offset`` is at (or past) the end of the file or only a partial line remains."""
        try:
            return offset >= (self._dir / name).stat().st_size
        except FileNotFoundError:
            return True

    def _read_file(self, name: str, offset: int, budget: int) -> tuple[bytes, int]:
        """Read complete lines of one file from ``offset``; return ``(bytes, new_offset)``.

        A file shorter than ``offset`` was recreated and is read from the start. Reading
        stops at the last newline so a half-written line is never parsed. Once a *newer*
        file exists, this old file is taken to its end including a leftover partial line
        (writers append whole lines, so it can only be garbage and :meth:`_parse` skips it).
        """
        path = self._dir / name
        size = path.stat().st_size
        if size < offset:
            offset = 0
        with open(path, "rb") as stream:
            stream.seek(offset)
            data = stream.read(max(0, min(size - offset, budget)))
        if offset + len(data) >= size and any(f > name for f in self._files()):
            return data, offset + len(data)  # day over: take everything, damaged tail is skipped by _parse
        end = data.rfind(b"\n") + 1
        return data[:end], offset + end

    @staticmethod
    def _parse(chunk: bytes) -> list[dict]:
        """Parse JSON lines, skipping blank or damaged ones."""
        rows = []
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows
