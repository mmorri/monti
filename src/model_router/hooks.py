"""Pre/post tool hooks loaded from `.monti/hooks.yaml` and user config.

Example `hooks.yaml`:
  pre_tool:
    - tool: run_shell
      command: "echo checking"
  post_tool:
    - tool: edit_file
      command: "ruff check --fix $MONTI_TOOL_PATH"
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

HOOK_TIMEOUT_S = 15.0
HOOK_OUTPUT_LIMIT = 4000


def _config_root() -> Path:
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    return Path(override) if override else (Path.home() / ".config" / "model-router")


@dataclass
class HookRule:
    event: str  # "pre_tool" | "post_tool"
    tool: str   # exact tool name or "*"
    command: str
    timeout: float = HOOK_TIMEOUT_S


@dataclass
class HookResult:
    blocked: bool = False
    notes: list[str] = field(default_factory=list)


class HookRunner:
    def __init__(self, rules: list[HookRule] | None = None, *, workspace: Path):
        self.rules = list(rules or [])
        self.workspace = workspace.resolve()

    def _matching(self, event: str, tool_name: str) -> list[HookRule]:
        return [
            r for r in self.rules
            if r.event == event and (r.tool == "*" or r.tool == tool_name)
        ]

    def _safe_env(self, event: str, tool_name: str, args: dict) -> dict[str, str]:
        # Whitelisted minimal env — never pass secret env vars to hook children.
        env: dict[str, str] = {
            k: v for k, v in (
                ("PATH", os.environ.get("PATH")),
                ("HOME", os.environ.get("HOME")),
                ("USER", os.environ.get("USER")),
                ("LANG", os.environ.get("LANG")),
                ("LC_ALL", os.environ.get("LC_ALL")),
                ("TERM", os.environ.get("TERM")),
                ("TMPDIR", os.environ.get("TMPDIR")),
                ("PYTHONPATH", os.environ.get("PYTHONPATH")),
                ("VIRTUAL_ENV", os.environ.get("VIRTUAL_ENV")),
            ) if v is not None
        }
        env["MONTI_HOOK_EVENT"] = event
        env["MONTI_TOOL_NAME"] = tool_name
        env["MONTI_WORKSPACE"] = str(self.workspace)
        if isinstance(args.get("path"), str):
            env["MONTI_TOOL_PATH"] = args["path"]
        return env

    def run(
        self,
        event: str,
        tool_name: str,
        args: dict,
        *,
        result_text: str = "",
    ) -> HookResult:
        matches = self._matching(event, tool_name)
        if not matches:
            return HookResult()
        outcome = HookResult()
        payload = json.dumps({
            "event": event,
            "tool": tool_name,
            "args": args,
            "workspace": str(self.workspace),
            "result": result_text[:2000],
        }).encode("utf-8")
        for rule in matches:
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-c", rule.command],
                    input=payload,
                    cwd=str(self.workspace),
                    env=self._safe_env(event, tool_name, args),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=rule.timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                outcome.notes.append(f"[hook {event}/{rule.tool} error: {exc}]")
                continue
            out = (proc.stdout or b"").decode("utf-8", "replace").strip()[:HOOK_OUTPUT_LIMIT]
            if out:
                outcome.notes.append(f"[hook {event}/{rule.tool}] {out}")
            # Exit code 2 on pre_tool blocks the tool call cleanly.
            if event == "pre_tool" and proc.returncode == 2:
                outcome.blocked = True
                if not out:
                    outcome.notes.append(f"Blocked by pre_tool hook for {tool_name}.")
                break
        return outcome


def _parse_hooks_file(path: Path) -> list[HookRule]:
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(raw, dict):
        return []
    rules: list[HookRule] = []
    for event in ("pre_tool", "post_tool"):
        entries = raw.get(event)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            cmd = str(item.get("command") or "").strip()
            tool = str(item.get("tool") or "*").strip()
            if not cmd:
                continue
            timeout = float(item.get("timeout") or HOOK_TIMEOUT_S)
            rules.append(HookRule(event=event, tool=tool, command=cmd, timeout=timeout))
    return rules


def load_hooks(
    workspace: Path,
    *,
    config_root: Path | None = None,
    trust_workspace: bool = False,
) -> HookRunner:
    """Load global hooks and, when explicitly approved, workspace hooks."""
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    rules: list[HookRule] = []
    rules.extend(_parse_hooks_file(cfg / "hooks.yaml"))
    if trust_workspace:
        rules.extend(_parse_hooks_file(ws / ".monti" / "hooks.yaml"))
    return HookRunner(rules, workspace=ws)
