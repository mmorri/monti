"""Log rotation and session retention (bounded on-disk growth)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from model_router.cli import _read_jsonl
from model_router.log import JsonlLog, rotated_log_paths
from model_router.sessions import SessionStore


def test_jsonl_log_rotates_by_size(tmp_path: Path):
    path = tmp_path / "requests.jsonl"
    log = JsonlLog(path, max_bytes=300, backups=2)
    for index in range(40):
        log.append({"n": index, "payload": "x" * 20})

    segments = rotated_log_paths(path)
    assert segments, "rotated segments should exist"
    assert all(segment.is_file() for segment in segments)
    assert segments[-1] == path
    # At most backups + live segment survive.
    assert len(segments) <= 3
    for segment in segments:
        assert segment.stat().st_size <= 300 + 120  # one record may overshoot the check window

    records = _read_jsonl(path)
    assert records[-1]["n"] == 39
    numbers = [record["n"] for record in records]
    assert numbers == sorted(numbers), "segments must read oldest-first"
    assert len(numbers) < 40, "rotation must actually discard the oldest history"


def test_jsonl_log_no_rotation_when_disabled(tmp_path: Path):
    path = tmp_path / "requests.jsonl"
    log = JsonlLog(path, max_bytes=0, backups=0)
    for index in range(10):
        log.append({"n": index})
    assert [p.name for p in rotated_log_paths(path)] == ["requests.jsonl"]
    assert len(_read_jsonl(path)) == 10


def _save(store: SessionStore, session_id: str, when: float | None = None) -> Path:
    path = store.save(
        session_id,
        workspace=Path("."),
        messages=[{"role": "user", "content": f"task {session_id}"}],
    )
    if when is not None:
        os.utime(path, (when, when))
    return path


def test_session_prune_keeps_newest(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    base = 1_700_000_000.0
    for index in range(5):
        _save(store, f"session{index}", when=base + index * 100)

    removed = store.prune(keep=2)

    assert removed == 3
    remaining = sorted(p.stem for p in (tmp_path / "sessions").glob("*.json"))
    assert remaining == ["session3", "session4"]


def test_session_save_enforces_retention(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    store.MAX_SESSIONS = 2
    base = 1_700_000_000.0
    for index in range(4):
        _save(store, f"session{index}", when=base + index * 100)
    # Each save prunes by mtime; forcing distinct mtimes makes the winner stable.
    remaining = sorted(p.stem for p in (tmp_path / "sessions").glob("*.json"))
    assert len(remaining) <= 2


def test_session_prune_rejects_zero_keep(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    with pytest.raises(ValueError, match="keep"):
        store.prune(keep=0)


def test_session_prune_removes_stale_temp_files(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    _save(store, "session0")
    stale = tmp_path / "sessions" / ".session-deadbeef.tmp"
    stale.write_text("partial", encoding="utf-8")

    removed = store.prune(keep=10)

    assert removed == 1
    assert not stale.exists()
    assert (tmp_path / "sessions" / "session0.json").is_file()


def test_rotated_segments_are_valid_jsonl(tmp_path: Path):
    path = tmp_path / "classifications.jsonl"
    log = JsonlLog(path, max_bytes=200, backups=3)
    for index in range(30):
        log.append({"verdict": "easy", "n": index})
    for segment in rotated_log_paths(path):
        for line in segment.read_text(encoding="utf-8").splitlines():
            assert json.loads(line)["verdict"] == "easy"
