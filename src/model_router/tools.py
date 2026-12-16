"""Workspace tools with agy-style permissions and optional bwrap sandbox."""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import fnmatch
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .checkpoints import CheckpointManager
from .hooks import HookRunner
from .instructions import load_skill_content
from .http import request as http_request
from .mcp import MCPManager
from .permissions import PermissionEngine, format_rule, is_protected_config_path
from .sandbox import bwrap_available, run_sandboxed

OUTPUT_LIMIT = 24000
MATCH_LIMIT = 200
MAX_GREP_BYTES = 2 * 1024 * 1024
_PROTECTED_DIRS = frozenset({".git", ".aws", ".codex", ".agents"})
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "venv"})
READ_ONLY_TOOLS = frozenset({
    "list_files", "read_file", "find_files", "grep_files",
    "load_skill", "git_status", "git_diff", "git_log", "git_show",
})
MUTATING_TOOLS = frozenset({"write_file", "edit_file", "run_shell"})
MAX_TASKS = 20
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_TASK_STATUSES = frozenset({"pending", "in_progress", "completed", "cancelled"})
_GIT_REV = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/^~-]{0,79}$")

# Approval callback: returns True/False, or ("once"|"session"|"deny", optional widened target).
ApproveFn = Callable[..., object]
AskUserFn = Callable[[str, list[str]], str]


def make_unified_diff(label: str, old: str, new: str, *, max_lines: int = 80) -> str:
    """Compact unified diff for edit/write approvals and transcript previews."""
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"a/{label}", tofile=f"b/{label}", n=2, lineterm="",
    ))
    if not lines:
        return "(no changes)"
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines]) + f"\n... (+{len(lines) - max_lines} more diff lines)"
    return "\n".join(lines)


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
    _tool("load_skill", "Load an available Agent Skill's full instructions by exact name "
          "(see the Available skills list in the system prompt). Call this when a "
          "skill clearly matches the task; follow the loaded instructions.",
          {"name": {"type": "string", "description": "Exact skill name"}},
          ["name"]),
    _tool("git_status", "Show git working-tree status (branch, staged/unstaged/untracked files). "
          "Read-only.",
          {}, []),
    _tool("git_diff", "Show the git diff for unstaged changes (or staged with staged=true). "
          "Optionally restrict to a workspace path. Read-only.",
          {"staged": {"type": "boolean", "description": "Show staged diff instead of unstaged"},
           "path": {"type": "string", "description": "Optional workspace-relative path filter"}},
          []),
    _tool("git_log", "Show recent commits (hash, date, subject). Optionally limit the count "
          "(default 20, max 50) or restrict to a workspace path. Read-only.",
          {"limit": {"type": "integer", "description": "How many commits to show (1-50)"},
           "path": {"type": "string", "description": "Optional workspace-relative path filter"}},
          []),
    _tool("git_show", "Show one commit: message, changed-file stat, and patch. "
          "rev is HEAD, HEAD~N, a branch name, or a hex sha. Optionally restrict the "
          "patch to a workspace path. Read-only.",
          {"rev": {"type": "string", "description": "Commit-ish; defaults to HEAD"},
           "path": {"type": "string", "description": "Optional workspace-relative path filter"}},
          []),
    _tool("update_tasks", "Replace or merge the session task list for multi-step work. "
          "Keep at most one task in_progress, and mark items completed as you finish them. "
          "Does not change files.",
          {"tasks": {"type": "array", "description": "Task objects with id, content, and status",
                     "items": {"type": "object", "properties": {
                         "id": {"type": "string"},
                         "content": {"type": "string"},
                         "status": {"type": "string",
                                    "enum": ["pending", "in_progress", "completed", "cancelled"]},
                     }}},
           "merge": {"type": "boolean",
                     "description": "Update matching ids and append new ones; "
                                    "false replaces the whole list"}},
          ["tasks"]),
    _tool("ask_user", "Ask the user a clarifying question with optional discrete choices "
          "when genuinely blocked on a user decision.",
          {"question": {"type": "string", "description": "Concise question to display"},
           "options": {"type": "array", "items": {"type": "string"},
                       "description": "Optional short choices (2-5 items)"}},
          ["question"]),
]


def normalize_task(item: object) -> dict:
    """Validate one task object from the model or a saved session."""
    if not isinstance(item, dict):
        raise ValueError("each task must be an object with id, content, and status")
    task_id = item.get("id")
    content = item.get("content")
    status = item.get("status", "pending")
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise ValueError("task id must be 1-32 letters, digits, '_' or '-'")
    if not isinstance(content, str) or not content.strip():
        raise ValueError(f"task {task_id} needs nonempty content")
    content = " ".join(content.split())
    if len(content) > 160:
        raise ValueError(f"task {task_id} content is longer than 160 characters")
    if not isinstance(status, str) or status not in _TASK_STATUSES:
        raise ValueError(
            f"task {task_id} status must be pending, in_progress, completed, or cancelled")
    return {"id": task_id, "content": content, "status": status}


def tasks_from_saved(raw: object) -> list[dict]:
    """Restore a saved task list, dropping invalid rows and extra in-progress items."""
    if not isinstance(raw, list):
        return []
    tasks: list[dict] = []
    seen: set[str] = set()
    active = False
    for item in raw:
        try:
            task = normalize_task(item)
        except ValueError:
            continue
        if task["id"] in seen:
            continue
        if task["status"] == "in_progress":
            if active:
                task["status"] = "pending"
            active = True
        seen.add(task["id"])
        tasks.append(task)
        if len(tasks) >= MAX_TASKS:
            break
    return tasks


def format_task_list(tasks: list[dict]) -> str:
    """Plain checklist for tool results, /tasks, and the system prompt."""
    if not tasks:
        return "(no tasks)"
    marks = {"pending": " ", "in_progress": ">", "completed": "x", "cancelled": "-"}
    lines = [f"[{marks.get(task['status'], ' ')}] {task['id']}: {task['content']}"
             for task in tasks]
    open_n = sum(1 for task in tasks if task["status"] in ("pending", "in_progress"))
    lines.append(f"{open_n} open, {len(tasks)} total")
    return "\n".join(lines)


def _git_rev(raw: object) -> str:
    if (not isinstance(raw, str) or ".." in raw or not _GIT_REV.fullmatch(raw)):
        raise ValueError(
            "rev must name one commit, such as HEAD, HEAD~1, main, or a hex sha "
            "(no leading dash, ranges, or ':' path syntax)")
    return raw


def _denied() -> str:
    return "Denied by user. Do not retry this action without new instructions."


def _blocked(rule: str) -> str:
    return f"Blocked by permission deny rule covering {rule}."


class WorkspaceTools:
    def __init__(self, root: Path, approve: ApproveFn,
                 permissions: PermissionEngine | None = None,
                 *,
                 checkpoints: CheckpointManager | None = None,
                 hooks: HookRunner | None = None,
                 mcp: MCPManager | None = None,
                 ask_user_fn: AskUserFn | None = None,
                 cancel_event: threading.Event | None = None):
        self.root = root.resolve()
        self.approve = approve
        self.permissions = permissions or PermissionEngine(
            workspace=self.root, sandbox_available=bwrap_available())
        self.checkpoints = checkpoints
        self.hooks = hooks
        self.mcp = mcp
        self.ask_user_fn = ask_user_fn
        self.cancel_event = cancel_event
        self.plan_mode = False
        self.tasks: list[dict] = []

    def all_tool_schemas(self) -> list[dict]:
        """Built-in tools (filtered in Plan mode) plus discovered MCP tools."""
        base = (
            [t for t in TOOLS if t["function"]["name"] not in MUTATING_TOOLS]
            if self.plan_mode else list(TOOLS)
        )
        if self.mcp is not None:
            base.extend(self.mcp.openai_tools())
        return base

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

    def _run_git(self, argv: list[str]) -> str:
        """Fixed-argv git invocation in the workspace (never a shell string)."""
        git = shutil.which("git")
        if not git:
            return "Error: git is not installed or not on PATH."
        try:
            proc = subprocess.run(
                [git, "--no-pager", *argv], cwd=str(self.root),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"Error: git failed: {exc}"
        out = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()
            return f"Error: git exited {proc.returncode}: {err[:400]}"
        return out

    def _git_relpath(self, raw: object) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("path must be a nonempty string")
        target = self.path(raw)
        try:
            return target.relative_to(self.root).as_posix()
        except ValueError:
            raise ValueError("git path must stay inside the workspace") from None

    def _git_log(self, args: dict) -> str:
        limit = args.get("limit", 20)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ValueError("limit must be an integer") from None
        if limit < 1 or limit > 50:
            raise ValueError("limit must be between 1 and 50")
        argv = ["log", f"-n{limit}", "--format=%h%x09%ad%x09%s", "--date=short"]
        raw_path = args.get("path")
        if raw_path:
            argv.extend(["--", self._git_relpath(raw_path)])
        result = self._run_git(argv)
        if result.startswith("Error:"):
            return result
        return result.strip() or "(no commits)"

    def _git_show(self, args: dict) -> str:
        rev = _git_rev(args.get("rev") or "HEAD")
        # --stat alone suppresses the patch on current git; --patch keeps both.
        argv = ["show", "--stat", "--patch", "--format=medium", "--no-color", rev]
        raw_path = args.get("path")
        if raw_path:
            argv.extend(["--", self._git_relpath(raw_path)])
        result = self._run_git(argv)
        if result.startswith("Error:"):
            return result
        return result.strip() or "(empty)"

    def _update_tasks(self, args: dict) -> str:
        raw = args.get("tasks")
        if not isinstance(raw, list):
            raise ValueError("tasks must be a list")
        incoming = [normalize_task(item) for item in raw]
        ids = [task["id"] for task in incoming]
        if len(ids) != len(set(ids)):
            raise ValueError("task ids must be unique")
        if args.get("merge"):
            by_id = {task["id"]: dict(task) for task in self.tasks}
            order = [task["id"] for task in self.tasks]
            for task in incoming:
                if task["id"] not in by_id:
                    order.append(task["id"])
                by_id[task["id"]] = task
            merged = [by_id[task_id] for task_id in order]
        else:
            merged = incoming
        if len(merged) > MAX_TASKS:
            raise ValueError(f"task list is limited to {MAX_TASKS} items")
        active = [task["id"] for task in merged if task["status"] == "in_progress"]
        if len(active) > 1:
            raise ValueError("only one task may be in_progress")
        self.tasks = merged
        return format_task_list(self.tasks)

    def _run_host_shell(self, command: str) -> str:
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                command, shell=True, cwd=self.root,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            deadline = time.monotonic() + 120.0
            try:
                if self.cancel_event is None:
                    code = process.wait(timeout=120)
                else:
                    while True:
                        if self.cancel_event.is_set():
                            os.killpg(process.pid, signal.SIGKILL)
                            process.wait()
                            raise InterruptedError("Cancelled by user")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, 120)
                        try:
                            code = process.wait(timeout=min(0.1, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            continue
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
                    cancel_event=self.cancel_event,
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

    def _rg_find_files(self, pattern: str) -> list[str] | None:
        rg = shutil.which("rg")
        if not rg:
            return None
        try:
            proc = subprocess.run(
                [rg, "--files", "--glob", "!.git", "--glob", "!.aws",
                 "--glob", "!.codex", "--glob", "!.agents",
                 "--glob", "!node_modules", "--glob", "!__pycache__", "--glob", "!venv"],
                cwd=str(self.root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode not in (0, 1):
            return None
        matches: list[str] = []
        for raw in proc.stdout.decode("utf-8", "replace").splitlines():
            rel = raw.strip().lstrip("./")
            if not rel:
                continue
            candidate = self.root / rel
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(self.root) or is_protected_config_path(resolved):
                continue
            if self._matches_glob(rel, candidate.name, pattern):
                matches.append(rel)
                if len(matches) >= MATCH_LIMIT:
                    break
        return matches

    def _rg_grep_files(self, regex_body: str, base: Path,
                       glob_filter: str | None) -> list[str] | None:
        rg = shutil.which("rg")
        if not rg:
            return None
        argv = [
            rg, "-n", "--no-heading", "--color", "never",
            "--max-filesize", str(MAX_GREP_BYTES),
            "--glob", "!.git", "--glob", "!.aws",
            "--glob", "!.codex", "--glob", "!.agents",
            "--glob", "!node_modules", "--glob", "!__pycache__", "--glob", "!venv",
        ]
        if glob_filter:
            argv.extend(["--glob", glob_filter])
        argv.extend(["--", regex_body, str(base)])
        try:
            proc = subprocess.run(
                argv, cwd=str(self.root), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode == 2:
            # Regex error or rg issue — fall back to Python regex error check.
            return None
        matches: list[str] = []
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            if not line:
                continue
            # Normalize absolute prefix back to workspace-relative path.
            prefix = str(self.root) + os.sep
            if line.startswith(prefix):
                line = line[len(prefix):]
            file_part = line.split(":", 1)[0]
            try:
                resolved = (self.root / file_part).resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(self.root) or is_protected_config_path(resolved):
                continue
            matches.append(line[:540])
            if len(matches) >= MATCH_LIMIT:
                break
        return matches

    def execute(self, name: str, arguments: str) -> str:
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")

            if self.plan_mode and name in MUTATING_TOOLS:
                return (f"Blocked: Plan mode is read-only ({name} is disabled). "
                        "Inspect files and present your plan, or switch to Agent mode (Shift+Tab).")

            pre_notes: list[str] = []
            if self.hooks is not None:
                pre = self.hooks.run("pre_tool", name, args)
                pre_notes.extend(pre.notes)
                if pre.blocked:
                    return "\n".join(pre_notes) or f"Blocked by pre_tool hook for {name}."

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
                updated = (content.replace(old, new) if replace_all
                           else content.replace(old, new, 1))
                label = self._label(path)
                diff_text = make_unified_diff(label, content, updated)
                if not self._ask(
                        "write_file", path.as_posix(),
                        f"Edit {label} ({occurrences} replacement(s))?\n{diff_text}",
                        widenable=True):
                    if self.permissions.decide("write_file", path.as_posix()) == "deny":
                        return _blocked(format_rule("write_file", path.as_posix()))
                    return _denied()
                if self.checkpoints is not None:
                    self.checkpoints.snapshot_before_write(path)
                path.write_text(updated, encoding="utf-8")
                if self.checkpoints is not None:
                    self.checkpoints.snapshot_after_write(path)
                result = f"Edited {label} ({occurrences} replacement(s))\n{diff_text}"
            elif name == "find_files":
                pattern = args["pattern"]
                if not isinstance(pattern, str) or not pattern.strip():
                    raise ValueError("pattern must be a nonempty glob")
                rg_matches = self._rg_find_files(pattern)
                if rg_matches is not None:
                    matches = rg_matches
                else:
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
                rg_matches = self._rg_grep_files(regex_body, base, glob_filter)
                if rg_matches is not None:
                    matches = rg_matches
                else:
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
                old_text = path.read_text(encoding="utf-8") if path.is_file() else ""
                preview = (make_unified_diff(label, old_text, content)
                           if old_text else content[:2000])
                if not self._ask(
                        "write_file", path.as_posix(),
                        f"Write {label} ({len(content)} characters)?\n{preview}",
                        widenable=True):
                    if self.permissions.decide("write_file", path.as_posix()) == "deny":
                        return _blocked(format_rule("write_file", path.as_posix()))
                    return _denied()
                if self.checkpoints is not None:
                    self.checkpoints.snapshot_before_write(path)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                if self.checkpoints is not None:
                    self.checkpoints.snapshot_after_write(path)
                result = f"Wrote {label}" + (f"\n{preview}" if old_text else "")
            elif name == "run_shell":
                command = args["command"]
                if not isinstance(command, str) or not command.strip():
                    raise ValueError("command must be a nonempty string")
                result = self._run_shell(command.strip())
            elif name == "fetch_url":
                result = self._fetch_url(args["url"])
            elif name == "load_skill":
                skill_name = args.get("name")
                if not isinstance(skill_name, str) or not skill_name.strip():
                    raise ValueError("load_skill requires a skill name")
                result = load_skill_content(self.root, skill_name.strip())
            elif name == "git_status":
                result = self._run_git(["status", "--porcelain=v1", "--branch"]) or "(clean)"
            elif name == "git_diff":
                argv = ["diff"]
                if args.get("staged"):
                    argv.append("--staged")
                argv.append("--stat")
                stat_result = self._run_git(argv)
                argv[-1] = "--"
                raw_path = args.get("path")
                if raw_path:
                    argv.append(self._git_relpath(raw_path))
                diff_result = self._run_git(argv)
                if diff_result.startswith("Error:"):
                    result = diff_result
                elif stat_result.startswith("Error:"):
                    result = stat_result
                else:
                    result = (stat_result + diff_result).strip() or "(no changes)"
            elif name == "git_log":
                result = self._git_log(args)
            elif name == "git_show":
                result = self._git_show(args)
            elif name == "update_tasks":
                result = self._update_tasks(args)
            elif name == "ask_user":
                question = str(args.get("question") or "").strip()
                if not question:
                    raise ValueError("question must be a nonempty string")
                raw_opts = args.get("options") or []
                options = [str(o).strip() for o in raw_opts if str(o).strip()][:8]
                if self.ask_user_fn is None:
                    return "User input unavailable in non-interactive mode."
                answer = self.ask_user_fn(question, options)
                result = f"User answered: {answer}" if answer else "User did not answer."
            elif self.mcp is not None and self.mcp.has_tool(name):
                spec = self.mcp.tool_spec(name)
                target = f"{spec.server}:{spec.name}" if spec else name
                if not self._ask(
                        "mcp", target,
                        f"Call MCP tool {target}?\n{json.dumps(args)[:800]}",
                        widenable=True):
                    if self.permissions.decide("mcp", target) == "deny":
                        return _blocked(format_rule("mcp", target))
                    return _denied()
                result = self.mcp.call_tool(name, args)
            else:
                raise ValueError(f"unknown tool: {name}")

            if self.hooks is not None:
                post = self.hooks.run("post_tool", name, args, result_text=result)
                if post.notes:
                    result = result + "\n" + "\n".join(post.notes)
            if pre_notes:
                result = "\n".join(pre_notes) + "\n" + result
            return result[:OUTPUT_LIMIT] + ("\n[output truncated]" if len(result) > OUTPUT_LIMIT else "")
        except InterruptedError:
            raise
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
            return f"Error: {exc}"
