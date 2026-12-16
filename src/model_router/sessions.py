"""Persistent chat sessions (0600 JSON under ~/.config/model-router/sessions)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .store import config_root


@dataclass
class SessionMeta:
    session_id: str
    workspace: str
    title: str
    updated_at: float
    turns: int
    mode: str
    effort: str


def default_sessions_dir() -> Path:
    return config_root() / "sessions"


def _ensure_dir_0700(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass


def _first_user_title(messages: list[dict]) -> str:
    for msg in messages:
        if msg.get("role") == "user":
            text = str(msg.get("content") or "").strip()
            if text.startswith("[Compacted conversation summary]"):
                continue
            first_line = text.splitlines()[0].strip() if text else ""
            if first_line:
                return first_line[:72]
    return "(untitled)"


class SessionStore:
    """Save, list, and resume Monti agent sessions (mode 0600).

    Retention is bounded: only the ``MAX_SESSIONS`` most recently updated
    sessions are kept (enforced on every save), so the sessions directory
    cannot grow without limit on a long-lived install.
    """

    MAX_SESSIONS = 200

    def __init__(self, directory: Path | None = None):
        self.directory = directory or default_sessions_dir()

    def prune(self, keep: int | None = None) -> int:
        """Delete sessions beyond the `keep` most recently updated. Returns count."""
        keep = self.MAX_SESSIONS if keep is None else int(keep)
        if keep < 1:
            raise ValueError("keep must be at least 1")
        if not self.directory.is_dir():
            return 0
        removed = 0
        # Stale temp files from crashed saves are never valid sessions.
        for stale in self.directory.glob(".*.tmp"):
            try:
                stale.unlink()
                removed += 1
            except OSError:
                pass
        entries: list[tuple[float, Path]] = []
        for path in self.directory.glob("*.json"):
            try:
                entries.append((path.stat().st_mtime, path))
            except OSError:
                continue
        entries.sort(key=lambda item: item[0], reverse=True)
        for _mtime, path in entries[keep:]:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def path_for(self, session_id: str) -> Path:
        safe = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        if not safe:
            raise ValueError("invalid session id")
        return self.directory / f"{safe}.json"

    def save(
        self,
        session_id: str,
        *,
        workspace: Path,
        messages: list[dict],
        mode: str = "auto",
        effort: str = "medium",
        plan_mode: bool = False,
        preferred_model_key: str | None = None,
        preferred_provider: str | None = None,
        tasks: list | None = None,
    ) -> Path:
        _ensure_dir_0700(self.directory)
        now = time.time()
        target = self.path_for(session_id)
        created_at = now
        if target.is_file():
            try:
                old = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(old, dict) and old.get("created_at"):
                    created_at = float(old["created_at"])
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        turns = sum(1 for m in messages if m.get("role") == "user")
        payload = {
            "version": 1,
            "session_id": session_id,
            "workspace": str(workspace.resolve()),
            "title": _first_user_title(messages),
            "created_at": created_at,
            "updated_at": now,
            "turns": turns,
            "mode": mode,
            "effort": effort,
            "plan_mode": bool(plan_mode),
            "preferred_model_key": preferred_model_key,
            "preferred_provider": preferred_provider,
            "tasks": [dict(task) for task in (tasks or []) if isinstance(task, dict)],
            "messages": messages,
        }
        fd, tmp = tempfile.mkstemp(
            dir=str(self.directory), prefix=".session-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        try:
            if stat.S_IMODE(os.stat(target).st_mode) != 0o600:
                os.chmod(target, 0o600)
        except OSError:
            pass
        try:
            self.prune()
        except OSError:
            pass  # retention is best-effort; the save itself already succeeded
        return target

    def load(self, session_id: str) -> dict | None:
        # Support exact id or unique prefix match.
        try:
            exact = self.path_for(session_id)
        except ValueError:
            return None
        target = exact if exact.is_file() else None
        if target is None and self.directory.is_dir():
            matches = [
                p for p in sorted(self.directory.glob("*.json"))
                if p.stem.startswith(session_id)
            ]
            if len(matches) == 1:
                target = matches[0]
        if target is None:
            return None
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            return None
        return data

    def list_sessions(
        self,
        *,
        workspace: Path | None = None,
        limit: int = 30,
    ) -> list[SessionMeta]:
        if not self.directory.is_dir():
            return []
        ws_str = str(workspace.resolve()) if workspace is not None else None
        items: list[SessionMeta] = []
        for path in self.directory.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            ws = str(data.get("workspace") or "")
            if ws_str is not None and ws != ws_str:
                continue
            items.append(SessionMeta(
                session_id=str(data.get("session_id") or path.stem),
                workspace=ws,
                title=str(data.get("title") or "(untitled)"),
                updated_at=float(data.get("updated_at") or 0),
                turns=int(data.get("turns") or 0),
                mode=str(data.get("mode") or "auto"),
                effort=str(data.get("effort") or "medium"),
            ))
        items.sort(key=lambda s: s.updated_at, reverse=True)
        return items[:limit]

    def latest(self, *, workspace: Path | None = None) -> dict | None:
        metas = self.list_sessions(workspace=workspace, limit=1)
        if not metas:
            return None
        return self.load(metas[0].session_id)
