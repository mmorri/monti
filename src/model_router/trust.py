"""Digest-based approval for repository-provided hooks and MCP servers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

AUTOMATION_FILES = ("hooks.yaml", "mcp.json")


def _config_root() -> Path:
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    return Path(override) if override else (Path.home() / ".config" / "model-router")


def automation_fingerprints(workspace: Path) -> dict[str, str]:
    root = workspace.resolve() / ".monti"
    fingerprints: dict[str, str] = {}
    for name in AUTOMATION_FILES:
        path = root / name
        if not path.is_file():
            continue
        try:
            fingerprints[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return fingerprints


class WorkspaceTrust:
    def __init__(self, config_root: Path | None = None):
        self.root = config_root or _config_root()
        self.path = self.root / "trusted-workspaces.json"

    def _load(self) -> dict[str, dict[str, str]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        workspaces = raw.get("workspaces") if isinstance(raw, dict) else None
        if not isinstance(workspaces, dict):
            return {}
        return {
            str(workspace): {
                str(name): str(digest) for name, digest in files.items()
            }
            for workspace, files in workspaces.items()
            if isinstance(files, dict)
        }

    def is_trusted(self, workspace: Path) -> bool:
        fingerprints = automation_fingerprints(workspace)
        return bool(fingerprints) and self._load().get(str(workspace.resolve())) == fingerprints

    def trust(self, workspace: Path) -> dict[str, str]:
        fingerprints = automation_fingerprints(workspace)
        if not fingerprints:
            raise ValueError("No .monti/hooks.yaml or .monti/mcp.json found in this workspace.")
        records = self._load()
        records[str(workspace.resolve())] = fingerprints
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".trust-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "workspaces": records}, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return fingerprints

    def revoke(self, workspace: Path) -> bool:
        records = self._load()
        if records.pop(str(workspace.resolve()), None) is None:
            return False
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".trust-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "workspaces": records}, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return True
