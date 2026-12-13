"""Hierarchical instructions (AGENTS.md / CLAUDE.md), skills, and custom commands."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MAX_INSTRUCTIONS_CHARS = 32_000


def _config_root() -> Path:
    override = os.environ.get("MODEL_ROUTER_CONFIG_DIR")
    return Path(override) if override else (Path.home() / ".config" / "model-router")


def _repo_root(workspace: Path) -> Path:
    cur = workspace.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def load_instructions(workspace: Path, *, config_root: Path | None = None) -> str:
    """Merge global, repo-ancestor, and workspace AGENTS.md / CLAUDE.md files."""
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    repo = _repo_root(ws)

    # Order: global -> repo root -> intermediate dirs -> workspace (most specific last).
    chain: list[Path] = []
    if ws == repo or repo in ws.parents:
        cur = ws
        ancestors = [cur]
        while cur != repo and cur.parent != cur:
            cur = cur.parent
            ancestors.append(cur)
        chain.extend(reversed(ancestors))
    else:
        chain.append(ws)

    candidates: list[tuple[str, Path]] = [
        ("global", cfg / "AGENTS.md"),
        ("global", cfg / "CLAUDE.md"),
    ]
    for directory in chain:
        label = str(directory)
        candidates.append((label, directory / "AGENTS.md"))
        candidates.append((label, directory / "CLAUDE.md"))

    seen: set[Path] = set()
    sections: list[str] = []
    total = 0
    for label, path in candidates:
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        budget = MAX_INSTRUCTIONS_CHARS - total
        if budget <= 0:
            break
        chunk = text[:budget]
        sections.append(f"## Instructions ({resolved.name} · {label})\n{chunk}")
        total += len(chunk)
    return "\n\n".join(sections)


@dataclass
class SkillInfo:
    name: str
    description: str
    path: Path


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Minimal YAML-subset frontmatter parser for SKILL.md / command .md files."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        k = key.strip().lower()
        v = val.strip().strip('"').strip("'")
        if k and v:
            meta[k] = v
    body = "\n".join(lines[end + 1:]).strip()
    return meta, body


def discover_skills(workspace: Path, *, config_root: Path | None = None) -> list[SkillInfo]:
    """Discover SKILL.md files from user config and workspace `.monti/skills`."""
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    roots = [
        cfg / "skills",
        ws / ".monti" / "skills",
    ]
    found: dict[str, SkillInfo] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for skill_file in sorted(root.rglob("SKILL.md")):
            try:
                raw = skill_file.read_text(encoding="utf-8")
            except OSError:
                continue
            meta, body = _parse_frontmatter(raw)
            name = meta.get("name") or skill_file.parent.name
            desc = meta.get("description") or (
                body.splitlines()[0].lstrip("# ").strip() if body else ""
            )
            found[name] = SkillInfo(
                name=name,
                description=desc[:200],
                path=skill_file.resolve(),
            )
    return [found[k] for k in sorted(found)]


def format_skills_prompt(skills: list[SkillInfo]) -> str:
    if not skills:
        return ""
    lines = [
        "Available skills (read the SKILL.md file with read_file when relevant):"
    ]
    for skill in skills:
        desc = f" — {skill.description}" if skill.description else ""
        lines.append(f"- {skill.name} ({skill.path}){desc}")
    return "\n".join(lines)


@dataclass
class CustomCommand:
    name: str  # includes leading '/'
    description: str
    template: str
    path: Path


def discover_custom_commands(
    workspace: Path,
    *,
    config_root: Path | None = None,
) -> dict[str, CustomCommand]:
    """Load reusable prompt slash commands from `.monti/commands/*.md` & global."""
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    roots = [
        cfg / "commands",
        ws / ".monti" / "commands",
    ]
    commands: dict[str, CustomCommand] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for md_file in sorted(root.glob("*.md")):
            try:
                raw = md_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if not raw:
                continue
            meta, body = _parse_frontmatter(raw)
            slug = (meta.get("name") or md_file.stem).strip().lstrip("/").lower()
            if not slug:
                continue
            cmd = "/" + slug
            desc = meta.get("description") or (
                body.splitlines()[0].lstrip("# ").strip()[:80] if body else "custom command"
            )
            commands[cmd] = CustomCommand(
                name=cmd,
                description=desc,
                template=body or raw,
                path=md_file.resolve(),
            )
    return commands


def render_custom_command(cmd: CustomCommand, argument: str) -> str:
    """Substitute `$ARGUMENTS` (or append arguments) into a custom command template."""
    arg = (argument or "").strip()
    if "$ARGUMENTS" in cmd.template:
        return cmd.template.replace("$ARGUMENTS", arg)
    if arg:
        return f"{cmd.template}\n\n{arg}"
    return cmd.template
