"""Workspace tools with agy-style permissions and optional bwrap sandbox."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import fnmatch
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .http import request as http_request
from .permissions import PermissionEngine, format_rule, is_protected_config_path
from .sandbox import bwrap_available, run_sandboxed

OUTPUT_LIMIT = 24000
MATCH_LIMIT = 200
MAX_GREP_BYTES = 2 * 1024 * 1024
_PROTECTED_DIRS = frozenset({".git", ".aws", ".codex", ".agents"})
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "venv"})

# Approval callback: returns True/False, or ("once"|"session"|"deny", optional widened target).
ApproveFn = Callable[..., object]


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required, "additionalProperties": False},
    }}


TOOLS = [
    _tool("list_files", "List files in a workspace directory (excluding hidden entries).",
          {"path": {"type": "string", "description": "Relative directory; defaults to ."}}, []),
    _tool("read_file", "Read a UTF-8 file in the workspace or an allowed path. "
          "Optionally pass 1-based line offset and limit for large files.",
          {"path": {"type": "string"},
           "offset": {"type": "integer", "description": "1-based starting line number"},
           "limit": {"type": "integer", "description": "Maximum number of lines to read"}},
          ["path"]),
    _tool("write_file", "Create or replace a UTF-8 file in the workspace or an allowed path. "
          "Read existing files first.",
          {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _tool("edit_file", "Replace an exact text snippet in a file. Read the file "
          "first; the snippet must match exactly once unless replace_all is set.",
          {"path": {"type": "string"},
           "old": {"type": "string", "description": "Exact existing text to replace"},
           "new": {"type": "string"},
           "replace_all": {"type": "boolean", "description": "Replace every occurrence"}},
          ["path", "old", "new"]),
    _tool("find_files", "Find workspace files by glob pattern (e.g. '*.py', 'src/**/*.ts').",
          {"pattern": {"type": "string"}}, ["pattern"]),
    _tool("grep_files", "Search workspace file contents with a regular expression; returns "
          "'path:line:text' matches. Optionally restrict to a subdirectory and/or a "
          "filename glob.",
          {"pattern": {"type": "string"},
           "path": {"type": "string", "description": "Relative directory; defaults to ."},
           "glob": {"type": "string", "description": "Filename filter, e.g. '*.py'"}},
          ["pattern"]),
    _tool("run_shell", "Run a shell command in the workspace. Under the default permission "
          "preset, commands run inside a network-isolated sandbox when bubblewrap is "
          "available; host/network access requires approval.",
          {"command": {"type": "string"}}, ["command"]),
    _tool("fetch_url", "Fetch a URL over HTTP(S) and return truncated text. Requires "
          "read_url permission for the host (asks by default).",
          {"url": {"type": "string", "description": "http:// or https:// URL"}},
          ["url"]),
]


def _denied() -> str:
    return "Denied by user. Do not retry this action without new instructions."


def _blocked(rule: str) -> str:
    return f"Blocked by permission deny rule covering {rule}."


class WorkspaceTools:
    def __init__(self, root: Path, approve: ApproveFn,
                 permissions: PermissionEngine | None = None):
        self.root = root.resolve()
        self.approve = approve
        self.permissions = permissions or PermissionEngine(
            workspace=self.root, sandbox_available=bwrap_available())

    def _label(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return path.as_posix()

    def _protected(self, path: Path) -> bool:
        try:
            parts = path.resolve().relative_to(self.root).parts
        except ValueError:
            return False
        return any(part in _PROTECTED_DIRS for part in parts)

    def path(self, raw: str, *, write: bool = False) -> Path:
        """Resolve a tool path against workspace or granted extra roots."""
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        path = candidate.expanduser().resolve()
        if is_protected_config_path(path):
            raise ValueError("protected Monti config/token directory")
        if self._protected(path):
            # Hard deny unless an explicit allow/session rule covers it
            # (workspace preset defaults must not open .git/.aws/…).
            action = "write_file" if write else "read_file"
            explicit = self.permissions._lists_for(action, path.as_posix())
            if explicit != "allow":
                raise ValueError("protected workspace directory")
        if write:
            if not self.permissions.in_write_roots(path):
                # Still allow if permission engine will ask/allow via rules.
                if self.permissions.decide("write_file", path.as_posix()) == "deny":
                    raise ValueError("path is outside allowed write roots")
        else:
            if not self.permissions.in_read_roots(path):
                if self.permissions.decide("read_file", path.as_posix()) == "deny":
                    raise ValueError("path is outside allowed read roots")
        return path

    def _call_approve(self, message: str, **kwargs) -> object:
        try:
            return self.approve(message, **kwargs)
        except TypeError:
            return self.approve(message)

    def _ask(self, action: str, target: str, message: str,
             *, widenable: bool = False) -> bool:
        decision = self.permissions.decide(action, target)
        if decision == "deny":
            return False
        if decision == "allow":
            return True
        result = self._call_approve(
            message, action=action, target=target, widenable=widenable)
        return self._apply_approval(result, action, target, widenable=widenable)

    def _ask_unsandboxed(self, command: str, message: str) -> bool:
        decision = self.permissions.decide_unsandboxed_command(command)
        if decision == "deny":
            return False
        if decision == "allow":
            return True
        result = self._call_approve(
            message, action="command", target=command,
            widenable=False, unsandboxed=True)
        return self._apply_approval(result, "command", command, widenable=False)

    def _apply_approval(self, result: object, action: str, target: str,
                        *, widenable: bool) -> bool:
        if result is True:
            return True
        if result is False or result is None:
            return False
        if isinstance(result, str):
            kind = result.lower()
            if kind in {"y", "yes", "once", "allow"}:
                return True
            if kind in {"s", "session"}:
                self.permissions.grant_session(action, target)
                return True
            return False
        if isinstance(result, (tuple, list)) and result:
            kind = str(result[0]).lower()
            widened = str(result[1]) if len(result) > 1 and result[1] else target
            if kind in {"deny", "n", "no"}:
                return False
            grant_target = widened if widenable else target
            if kind in {"session", "s"}:
                # Validate widened target still covers the original.
                if widenable and not self._covers(action, grant_target, target):
                    grant_target = target
                self.permissions.grant_session(action, grant_target)
                return True
            if kind in {"once", "allow", "y", "yes"}:
                if widenable and len(result) > 1 and result[1]:
                    if self._covers(action, grant_target, target):
                        # One-shot widen for the rest of the turn ≈ session for Monti v1.
                        self.permissions.grant_session(action, grant_target)
                return True
        return False

    @staticmethod
    def _covers(action: str, grant_target: str, needed: str) -> bool:
        from .permissions import Rule, rule_matches
        try:
            rule = Rule(action, grant_target, format_rule(action, grant_target))
        except Exception:
            return False
        return rule_matches(rule, action, needed, for_allow=True)

    def _workspace_files(self) -> list[Path]:
        files: list[Path] = []
        for directory, subdirs, names in os.walk(self.root, onerror=lambda _e: None):
            subdirs[:] = sorted(
                d for d in subdirs
                if not d.startswith(".")
                and d not in _PROTECTED_DIRS
                and d not in _SKIP_DIRS
                and not is_protected_config_path(Path(directory) / d)
            )
            for name in sorted(names):
                if name.startswith("."):
                    continue
                candidate = Path(directory) / name
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(self.root):
                    continue
                if is_protected_config_path(resolved):
                    continue
                files.append(candidate)
        return files

    @staticmethod
    def _matches_glob(relative: str, filename: str, pattern: str) -> bool:
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(filename, pattern):
            return True
        if "**/" in pattern:
            collapsed = pattern.replace("**/", "")
            if fnmatch.fnmatch(relative, collapsed):
                return True
        return False

    def _run_host_shell(self, command: str) -> str:
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                command, shell=True, cwd=self.root,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise ValueError("shell command timed out after 120 seconds") from None
            except BaseException:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise
            output.seek(0)
            body = output.read(OUTPUT_LIMIT + 1).decode("utf-8", "replace")
        return f"Exit code: {code}\n{body}"

    def _run_shell(self, command: str) -> str:
        perms = self.permissions
        use_sandbox = perms.use_sandbox and bwrap_available()
        if use_sandbox:
            # Sandboxed path: permission default is allow under Default.
            decision = perms.decide("command", command)
            if decision == "deny":
                return _blocked(format_rule("command", command))
            if decision == "ask":
                if not self._ask(
                        "command", command,
                        f"Run sandboxed shell command in {self.root}?\n{command}"):
                    return _denied()
            try:
                code, body = run_sandboxed(
                    command,
                    cwd=self.root,
                    read_roots=list(perms.extra_read_roots),
                    write_roots=list(perms.extra_write_roots),
                )
                return f"Exit code: {code}\n{body}"
            except TimeoutError as exc:
                raise ValueError(str(exc)) from None
            except RuntimeError:
                use_sandbox = False  # fall through to host ask

        # Host / unsandboxed.
        if not self._ask_unsandboxed(
                command,
                f"Run host shell command in {self.root} "
                f"(outside sandbox / network-capable)?\n{command}"):
            # If deny rule hit inside decide_unsandboxed via approve false from deny:
            if perms.decide_unsandboxed_command(command) == "deny":
                return _blocked(format_rule("command", command))
            return _denied()
        return self._run_host_shell(command)

    def _fetch_url(self, url: str) -> str:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url must be a nonempty string")
        parsed = urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("url must be http:// or https://")
        host = parsed.hostname or parsed.netloc.split("@")[-1]
        if not host:
            raise ValueError("url host is missing")
        decision = self.permissions.decide("read_url", host)
        if decision == "deny":
            return _blocked(format_rule("read_url", host))
        if decision == "ask":
            if not self._ask(
                    "read_url", host,
                    f"Fetch URL from {host}?\n{url}",
                    widenable=True):
                return _denied()
        try:
            resp = http_request("GET", url.strip(), timeout=30)
        except Exception as exc:  # noqa: BLE001 — surface fetch failures to the model
            return f"Error: {exc}"
        if resp.status >= 400:
            return f"Error: HTTP {resp.status}"
        text = resp.body.decode("utf-8", "replace")
        return text[:OUTPUT_LIMIT] + ("\n[output truncated]" if len(text) > OUTPUT_LIMIT else "")

    def execute(self, name: str, arguments: str) -> str:
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            if name == "list_files":
                directory = self.path(args.get("path", "."))
                result = "\n".join(p.name + ("/" if p.is_dir() else "")
                                   for p in sorted(directory.iterdir()) if not p.name.startswith("."))
            elif name == "read_file":
                target = self.path(args["path"])
                if not self._ask(
                        "read_file", target.as_posix(),
                        f"Read {self._label(target)}?",
                        widenable=True):
                    if self.permissions.decide("read_file", target.as_posix()) == "deny":
                        return _blocked(format_rule("read_file", target.as_posix()))
                    return _denied()
                offset = args.get("offset")
                limit = args.get("limit")
                if offset is None and limit is None:
                    with target.open(encoding="utf-8") as handle:
                        result = handle.read(OUTPUT_LIMIT + 1)
                else:
                    start = 1 if offset is None else int(offset)
                    max_lines = 200 if limit is None else int(limit)
                    if start < 1 or max_lines < 1:
                        raise ValueError("offset and limit must be positive integers")
                    lines: list[str] = []
                    with target.open(encoding="utf-8") as handle:
                        for lineno, line in enumerate(handle, 1):
                            if lineno < start:
                                continue
                            if len(lines) >= max_lines:
                                break
                            lines.append(f"{lineno}: {line.rstrip()}")
                    result = "\n".join(lines)
            elif name == "edit_file":
                path = self.path(args["path"], write=True)
                old, new = args["old"], args["new"]
                replace_all = bool(args.get("replace_all"))
                if not isinstance(old, str) or not isinstance(new, str) or not old:
                    raise ValueError("old and new must be nonempty strings")
                content = path.read_text(encoding="utf-8")
                occurrences = content.count(old)
                if not occurrences:
                    raise ValueError("old text not found in the file; re-read it and "
                                     "copy the snippet exactly")
                if occurrences > 1 and not replace_all:
                    raise ValueError(f"old text matches {occurrences} times; add more "
                                     "context to make it unique or set replace_all")
                label = self._label(path)
                preview = f"old: {old[:400]!r}\nnew: {new[:400]!r}"
                if not self._ask(
                        "write_file", path.as_posix(),
                        f"Edit {label} ({occurrences} replacement(s))?\n{preview}",
                        widenable=True):
                    if self.permissions.decide("write_file", path.as_posix()) == "deny":
                        return _blocked(format_rule("write_file", path.as_posix()))
                    return _denied()
                path.write_text(content.replace(old, new) if replace_all
                                else content.replace(old, new, 1), encoding="utf-8")
                result = f"Edited {label} ({occurrences} replacement(s))"
            elif name == "find_files":
                pattern = args["pattern"]
                if not isinstance(pattern, str) or not pattern.strip():
                    raise ValueError("pattern must be a nonempty glob")
                matches = []
                for file in self._workspace_files():
                    relative = file.relative_to(self.root).as_posix()
                    if self._matches_glob(relative, file.name, pattern):
                        matches.append(relative)
                        if len(matches) >= MATCH_LIMIT:
                            break
                result = "\n".join(matches) or "no matches"
            elif name == "grep_files":
                regex_body = args["pattern"]
                if not isinstance(regex_body, str) or not regex_body.strip():
                    raise ValueError("pattern must be a nonempty regular expression")
                try:
                    regex = re.compile(regex_body)
                except re.error as exc:
                    raise ValueError(f"invalid regular expression: {exc}") from None
                base = self.path(args.get("path", "."))
                glob_filter = args.get("glob")
                matches = []
                for file in self._workspace_files():
                    if not file.is_relative_to(base):
                        continue
                    if glob_filter and not fnmatch.fnmatch(file.name, glob_filter):
                        continue
                    try:
                        if file.stat().st_size > MAX_GREP_BYTES:
                            continue
                        text = file.read_text(encoding="utf-8")
                    except (UnicodeDecodeError, OSError):
                        continue
                    for lineno, line in enumerate(text.splitlines(), 1):
                        if regex.search(line):
                            matches.append(f"{file.relative_to(self.root).as_posix()}"
                                           f":{lineno}:{line[:500]}")
                            if len(matches) >= MATCH_LIMIT:
                                break
                    if len(matches) >= MATCH_LIMIT:
                        break
                result = "\n".join(matches) or "no matches"
            elif name == "write_file":
                path = self.path(args["path"], write=True)
                content = args["content"]
                if not isinstance(content, str):
                    raise ValueError("content must be a string")
                label = self._label(path)
                preview = content[:2000]
                if not self._ask(
                        "write_file", path.as_posix(),
                        f"Write {label} ({len(content)} characters)?\n{preview}",
                        widenable=True):
                    if self.permissions.decide("write_file", path.as_posix()) == "deny":
                        return _blocked(format_rule("write_file", path.as_posix()))
                    return _denied()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                result = f"Wrote {label}"
            elif name == "run_shell":
                command = args["command"]
                if not isinstance(command, str) or not command.strip():
                    raise ValueError("command must be a nonempty string")
                result = self._run_shell(command.strip())
            elif name == "fetch_url":
                result = self._fetch_url(args["url"])
            else:
                raise ValueError(f"unknown tool: {name}")
            return result[:OUTPUT_LIMIT] + ("\n[output truncated]" if len(result) > OUTPUT_LIMIT else "")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return f"Error: {exc}"
