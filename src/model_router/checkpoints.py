"""Per-turn file checkpoints for /undo (rewind workspace edits safely)."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


def _file_digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_restore(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".monti-undo-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


@dataclass
class FileSnapshot:
    path: Path
    existed: bool
    content: bytes = b""
    mode: int = 0o600
    after_sha256: str | None = None


@dataclass
class TurnCheckpoint:
    turn_id: str
    files: dict[Path, FileSnapshot] = field(default_factory=dict)


class CheckpointManager:
    """Bounded in-memory checkpoints with conflict detection before restoration."""

    MAX_TURNS = 50
    MAX_FILE_BYTES = 10 * 1024 * 1024
    MAX_TOTAL_BYTES = 50 * 1024 * 1024

    def __init__(self) -> None:
        self._stack: list[TurnCheckpoint] = []
        self._active: TurnCheckpoint | None = None

    def begin_turn(self, turn_id: str) -> None:
        self._active = TurnCheckpoint(turn_id=turn_id)

    def snapshot_before_write(self, path: Path) -> None:
        if self._active is None:
            return
        resolved = path.resolve()
        if resolved in self._active.files:
            return
        if resolved.is_file():
            size = resolved.stat().st_size
            if size > self.MAX_FILE_BYTES:
                raise ValueError(
                    f"Cannot checkpoint {resolved.name}: {size} bytes exceeds the "
                    f"{self.MAX_FILE_BYTES}-byte undo limit.")
            data = resolved.read_bytes()
            self._active.files[resolved] = FileSnapshot(
                path=resolved,
                existed=True,
                content=data,
                mode=stat.S_IMODE(resolved.stat().st_mode),
            )
        else:
            self._active.files[resolved] = FileSnapshot(path=resolved, existed=False)

    def snapshot_after_write(self, path: Path) -> None:
        if self._active is None:
            return
        resolved = path.resolve()
        snap = self._active.files.get(resolved)
        if snap is not None:
            snap.after_sha256 = _file_digest(resolved)

    def commit_turn(self) -> None:
        if self._active is None:
            return
        self._stack.append(self._active)
        self._active = None
        while (
            len(self._stack) > self.MAX_TURNS
            or sum(
                len(snap.content)
                for checkpoint in self._stack
                for snap in checkpoint.files.values()
            ) > self.MAX_TOTAL_BYTES
        ):
            self._stack.pop(0)

    def discard_active(self) -> None:
        self._active = None

    def clear(self) -> None:
        self._stack.clear()
        self._active = None

    def can_undo(self) -> bool:
        return bool(self._stack)

    @staticmethod
    def _validate_current(cp: TurnCheckpoint) -> None:
        conflicts: list[str] = []
        for snap in cp.files.values():
            expected = snap.after_sha256
            if expected is None:
                expected = hashlib.sha256(snap.content).hexdigest() if snap.existed else None
            try:
                current = _file_digest(snap.path)
            except OSError:
                current = None
            if current != expected:
                conflicts.append(snap.path.name)
        if conflicts:
            raise ValueError(
                "Undo refused because files changed after this turn: "
                + ", ".join(sorted(conflicts))
                + ". Review those files manually; no files were restored.")

    def undo_last_turn(self) -> tuple[TurnCheckpoint, list[str]]:
        if not self._stack:
            raise ValueError("Nothing to undo in this session.")
        cp = self._stack[-1]
        self._validate_current(cp)
        restored: list[str] = []
        for snap in cp.files.values():
            if snap.after_sha256 is None:
                continue
            if snap.existed:
                _atomic_restore(snap.path, snap.content, snap.mode)
                restored.append(f"restored {snap.path.name}")
            else:
                try:
                    snap.path.unlink()
                    restored.append(f"removed {snap.path.name}")
                except FileNotFoundError:
                    pass
        self._stack.pop()
        return cp, restored
