"""Structured JSONL logs: requests + classifications.

Files rotate by size (`requests.jsonl` -> `requests.jsonl.1` -> ...) so a
long-lived `monti serve` cannot grow the log directory without bound.
Readers that want full history use :func:`rotated_log_paths`, oldest first.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3


def rotated_log_paths(path: Path) -> list[Path]:
    """Existing segments for `path`, oldest first (backups then the live file)."""
    segments: list[Path] = []
    for index in range(LOG_BACKUPS, 0, -1):
        candidate = Path(f"{path}.{index}")
        if candidate.is_file():
            segments.append(candidate)
    if path.is_file():
        segments.append(path)
    return segments


class JsonlLog:
    def __init__(self, path: Path, *, max_bytes: int = MAX_LOG_BYTES,
                 backups: int = LOG_BACKUPS):
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass

    def _rotate(self) -> None:
        """Shift segments up one slot; the oldest backup is discarded."""
        for index in range(self.backups - 1, 0, -1):
            src = Path(f"{self.path}.{index}")
            dst = Path(f"{self.path}.{index + 1}")
            if src.is_file():
                os.replace(src, dst)
        if self.backups >= 1 and self.path.is_file():
            os.replace(self.path, Path(f"{self.path}.1"))

    def _open(self) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(self.path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        return fd

    def append(self, record: dict) -> None:
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **record}
        line = (json.dumps(entry) + "\n").encode("utf-8")
        with self._lock:
            fd = self._open()
            closed = False
            try:
                if self.backups > 0 and self.max_bytes > 0:
                    size = os.fstat(fd).st_size
                    if size > 0 and size + len(line) > self.max_bytes:
                        os.close(fd)
                        closed = True
                        self._rotate()
                        fd = self._open()
                with os.fdopen(fd, "wb") as handle:
                    closed = True
                    handle.write(line)
            finally:
                if not closed:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def __call__(self, record: dict) -> None:
        self.append(record)


class RequestLog(JsonlLog):
    pass


class ClassificationLog(JsonlLog):
    pass
