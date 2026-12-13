"""Agy-style permission engine: action(target) with Deny > Ask > Allow."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

Decision = Literal["allow", "ask", "deny"]
Preset = Literal["default", "request_review", "turbo"]

ACTIONS = frozenset({
    "read_file", "write_file", "read_url", "command", "mcp",
})

PRESETS = frozenset({"default", "request_review", "turbo"})

# Shell constructs that hide arbitrary execution — force full-line match (agy).
_DANGEROUS_SHELL = re.compile(
    r"(\$\(|`|<\(|\$\(\(|\{[^{},\s]+,[^}]+\}|"
    r"(?:^|[\s;|&])(?:sudo|doas)\b|"
    r"(?:^|[=\s])(?:eval|exec|source|\.)\s|"
    r"--to-command|/dev/tcp/|/dev/udp/)"
)

_RULE_RE = re.compile(r"^([a-z_]+)\((.*)\)$", re.DOTALL)


@dataclass(frozen=True)
class Rule:
    action: str
    target: str
    raw: str


@dataclass
class PermissionConfig:
    preset: Preset = "default"
    allow: list[Rule] = field(default_factory=list)
    ask: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    sandbox: bool | None = None  # None = follow preset


def parse_rule(raw: str) -> Rule:
    text = (raw or "").strip()
    match = _RULE_RE.match(text)
    if not match:
        raise ValueError(f"invalid permission rule: {raw!r}")
    action, target = match.group(1), match.group(2)
    if action not in ACTIONS:
        raise ValueError(f"unsupported permission action: {action}")
    return Rule(action=action, target=target, raw=text)


def format_rule(action: str, target: str) -> str:
    return f"{action}({target})"


def default_permissions_path() -> Path:
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    base = Path(override) if override else (Path.home() / ".config" / "model-router")
    return base / "permissions.yaml"


def protected_config_roots() -> tuple[Path, ...]:
    """Config/token store roots always denied to agent file tools."""
    default_root = (Path.home() / ".config" / "model-router").resolve()
    roots = [default_root]
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    if override and override.strip():
        custom = Path(override).expanduser().resolve()
        if custom != default_root:
            roots.append(custom)
    return tuple(roots)


def is_protected_config_path(path: str | Path, *, base: Path | None = None) -> bool:
    """Return True if path resolves inside Monti's config/token store root."""
    try:
        candidate_path = Path(path).expanduser()
        if not candidate_path.is_absolute() and base is not None:
            candidate_path = base / candidate_path
        candidate = candidate_path.resolve()
    except OSError:
        return True  # fail closed on unresolvable paths
    for root in protected_config_roots():
        try:
            if candidate.is_relative_to(root):
                return True
        except (OSError, ValueError):
            continue
    return False


def _expand_path(target: str) -> str:
    return str(Path(target).expanduser())


def _normalize_path(path: str | Path) -> str:
    return Path(path).expanduser().resolve().as_posix()


def _path_matches(rule_target: str, path: str) -> bool:
    if rule_target == "*":
        return True
    target = _normalize_path(_expand_path(rule_target))
    candidate = _normalize_path(path)
    if candidate == target:
        return True
    prefix = target if target.endswith("/") else target + "/"
    return candidate.startswith(prefix)


def _domain_matches(rule_target: str, host: str) -> bool:
    if rule_target == "*":
        return True
    rule = rule_target.lower().rstrip(".")
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    return host == rule or host.endswith("." + rule)


def _command_needs_exact(command: str) -> bool:
    return bool(_DANGEROUS_SHELL.search(command))


def _command_matches(rule_target: str, command: str, *,
                     force_exact_on_danger: bool = True) -> bool:
    command = command.strip()
    if rule_target == "*":
        # Wildcard still matches dangerous commands (deny/ask/allow *).
        return True
    if rule_target.startswith("regex:"):
        pattern = rule_target[len("regex:"):]
        try:
            return bool(re.search(pattern, command))
        except re.error:
            return False
    if force_exact_on_danger and _command_needs_exact(command):
        return command == rule_target
    # Token-prefix match: rule "git" matches "git status" and "git status && git log"
    # but not "gitlog". Evaluate each simple segment of && || ; |
    segments = re.split(r"\s*(?:&&|\|\||;|\|)\s*", command)
    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue
        # Strip transparent wrappers
        tokens = segment.split()
        while tokens and tokens[0] in {"timeout", "nohup", "nice", "env", "command"}:
            if tokens[0] == "env":
                tokens = tokens[1:]
                while tokens and "=" in tokens[0]:
                    tokens = tokens[1:]
            elif tokens[0] == "timeout" and len(tokens) > 1:
                tokens = tokens[2:]  # timeout N cmd
            else:
                tokens = tokens[1:]
        if not tokens:
            return False
        joined = " ".join(tokens)
        if not (joined == rule_target or joined.startswith(rule_target + " ")):
            return False
    return bool(segments)


def rule_matches(rule: Rule, action: str, target: str,
                 *, for_allow: bool = False) -> bool:
    if rule.action != action:
        # write_file allow implies read_file; handled at decide-time via dual check
        return False
    if action in {"read_file", "write_file"}:
        return _path_matches(rule.target, target)
    if action == "read_url":
        return _domain_matches(rule.target, target)
    if action == "command":
        # Agy: dangerous constructs disable prefix matching for Allow only.
        # Deny/Ask still prefix-match so `command(sudo)` blocks `sudo rm`.
        return _command_matches(
            rule.target, target, force_exact_on_danger=for_allow)
    if action == "mcp":
        rt = rule.target.strip().lower()
        t = target.strip().lower()
        if rt == "*" or rt == t:
            return True
        if rt.endswith(":*"):
            return t.startswith(rt[:-1])
        return False
    return False


def load_permissions(path: Path | None = None) -> PermissionConfig:
    path = path or default_permissions_path()
    if not path.is_file():
        return PermissionConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: permissions root must be a mapping")
    preset = str(raw.get("preset", "default")).strip().lower()
    if preset not in PRESETS:
        raise ValueError(f"invalid permission preset: {preset}")
    cfg = PermissionConfig(preset=preset)  # type: ignore[arg-type]
    if "sandbox" in raw:
        cfg.sandbox = bool(raw["sandbox"])
    for key in ("allow", "ask", "deny"):
        items = raw.get(key) or []
        if not isinstance(items, list):
            raise ValueError(f"{path}: {key} must be a list")
        setattr(cfg, key, [parse_rule(str(item)) for item in items])
    return cfg


class PermissionEngine:
    """Evaluate tool operations against config + session grants."""

    def __init__(self, config: PermissionConfig | None = None, *,
                 workspace: Path,
                 sandbox_available: bool = False):
        self.config = config or PermissionConfig()
        self.workspace = workspace.resolve()
        self.sandbox_available = sandbox_available
        self.session_allow: list[Rule] = []
        self.extra_read_roots: list[Path] = []
        self.extra_write_roots: list[Path] = []
        # Effective preset: missing sandbox forces request_review for shell defaults.
        self.preset: Preset = self.config.preset
        if self.config.sandbox is False:
            self.use_sandbox = False
        elif self.config.sandbox is True:
            self.use_sandbox = sandbox_available
        else:
            self.use_sandbox = sandbox_available and self.preset == "default"
        if self.preset == "default" and not self.use_sandbox:
            # Agy: Default without sandbox behaves like Request Review for shell.
            self._shell_fallback_ask = True
        else:
            self._shell_fallback_ask = self.preset == "request_review"

    def add_dir(self, path: Path, *, write: bool = True) -> None:
        root = path.expanduser().resolve()
        if is_protected_config_path(root):
            return
        self.extra_read_roots.append(root)
        if write:
            self.extra_write_roots.append(root)
            self.grant_session("write_file", root.as_posix())
        else:
            self.grant_session("read_file", root.as_posix())

    def grant_session(self, action: str, target: str) -> Rule:
        rule = parse_rule(format_rule(action, target))
        self.session_allow.append(rule)
        if action == "write_file":
            # write implies read
            self.session_allow.append(parse_rule(format_rule("read_file", target)))
            try:
                resolved = Path(target).expanduser().resolve()
                if not is_protected_config_path(resolved):
                    self.extra_write_roots.append(resolved)
                    self.extra_read_roots.append(resolved)
            except OSError:
                pass
        elif action == "read_file":
            try:
                resolved = Path(target).expanduser().resolve()
                if not is_protected_config_path(resolved):
                    self.extra_read_roots.append(resolved)
            except OSError:
                pass
        return rule

    def _lists_for(self, action: str, target: str) -> Decision | None:
        # Hard deny Monti's own config/token store root for file tools regardless
        # of preset, allow rules, session grants, or --add-dir.
        if action in {"read_file", "write_file"} and is_protected_config_path(
                target, base=self.workspace):
            return "deny"
        # Deny > Ask > Allow across config + session (session is allow-only).
        for rule in self.config.deny:
            if rule_matches(rule, action, target, for_allow=False):
                return "deny"
            # deny read implies deny write
            if action == "write_file" and rule.action == "read_file" and rule_matches(
                    Rule("read_file", rule.target, rule.raw), "read_file", target,
                    for_allow=False):
                return "deny"
        for rule in self.config.ask:
            if rule_matches(rule, action, target, for_allow=False):
                return "ask"
        for rule in list(self.session_allow) + list(self.config.allow):
            if rule_matches(rule, action, target, for_allow=True):
                return "allow"
            # write allow implies read
            if action == "read_file" and rule.action == "write_file" and rule_matches(
                    Rule("write_file", rule.target, rule.raw), "write_file", target,
                    for_allow=True):
                return "allow"
        return None

    def in_workspace(self, path: Path) -> bool:
        try:
            return path.resolve().is_relative_to(self.workspace)
        except (OSError, ValueError):
            return False

    def in_read_roots(self, path: Path) -> bool:
        resolved = path.resolve()
        if is_protected_config_path(resolved):
            return False
        if self.in_workspace(resolved):
            return True
        for root in self.extra_read_roots:
            try:
                if resolved.is_relative_to(root):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def in_write_roots(self, path: Path) -> bool:
        resolved = path.resolve()
        if is_protected_config_path(resolved):
            return False
        if self.in_workspace(resolved):
            return True
        for root in self.extra_write_roots:
            try:
                if resolved.is_relative_to(root):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def decide(self, action: str, target: str) -> Decision:
        if action not in ACTIONS:
            return "deny"
        explicit = self._lists_for(action, target)
        if explicit is not None:
            return explicit

        if self.preset == "turbo":
            return "allow"

        if action in {"read_file", "write_file"}:
            try:
                path = Path(target).expanduser().resolve()
            except OSError:
                return "ask"
            if action == "read_file":
                if self.in_read_roots(path):
                    return "allow"
                return "ask"
            # write
            if self.in_write_roots(path):
                if self.preset == "request_review":
                    return "ask"
                return "allow"  # default: workspace writes free
            return "ask"

        if action == "read_url":
            return "ask"

        if action == "mcp":
            return "ask"

        if action == "command":
            if self.preset == "turbo":
                return "allow"
            if self.use_sandbox and not self._shell_fallback_ask:
                # Sandboxed commands are allowed by default; caller still runs
                # them inside bwrap. Unsboxed path asks separately.
                return "allow"
            return "ask"

        return "ask"

    def decide_unsandboxed_command(self, command: str) -> Decision:
        """Host (outside sandbox) command — always Ask unless allow/deny/turbo."""
        explicit = self._lists_for("command", command)
        if explicit is not None:
            return explicit
        if self.preset == "turbo":
            return "allow"
        return "ask"

    def summary(self) -> str:
        lines = [
            f"preset: {self.preset}",
            f"sandbox: {'on' if self.use_sandbox else 'off'}",
        ]
        for label, rules in (("allow", self.config.allow),
                             ("ask", self.config.ask),
                             ("deny", self.config.deny),
                             ("session", self.session_allow)):
            if rules:
                lines.append(f"{label}:")
                for rule in rules:
                    lines.append(f"  {rule.raw}")
        return "\n".join(lines)
