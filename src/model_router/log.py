"""Structured JSONL logs: requests + classifications."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class JsonlLog:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass

    def append(self, record: dict) -> None:
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **record}
        line = json.dumps(entry) + "\n"
        with self._lock:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            fd = os.open(self.path, flags, 0o600)
            closed = False
            try:
                try:
                    os.fchmod(fd, 0o600)
                except (AttributeError, OSError):
                    pass
                with os.fdopen(fd, "a", encoding="utf-8") as handle:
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
