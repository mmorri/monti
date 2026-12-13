"""Hierarchical instructions (AGENTS.md / CLAUDE.md), skills, and custom commands."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .store import config_root as _config_root

MAX_INSTRUCTIONS_CHARS = 32_000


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


SKILL_CONTENT_LIMIT = 20_000


@dataclass
class SkillInfo:
    name: str
    description: str
    path: Path
    # Skills root label this was discovered from, e.g. ".agents/skills".
    source: str = ""
    # Frontmatter `allowed-tools` value, shown to the model as a request;
    # Monti permission rules still decide whether calls actually run.
    allowed_tools: str = ""
    # True when the skill asks not to be invoked implicitly by the model
    # (Anthropic `disable-model-invocation`, Codex `allow_implicit_invocation`).
    manual_only: bool = False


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
    block: list[str] = []
    block_style = ""
    block_key = ""

    def flush_block() -> None:
        if not block_key:
            return
        sep = "\n" if block_style.startswith("|") else " "
        meta[block_key] = sep.join(part.strip() for part in block if part.strip())

    for line in lines[1:end]:
        if block_key and (not line.strip() or line[:1] in (" ", "\t")):
            block.append(line)
            continue
        flush_block()
        block, block_key, block_style = [], "", ""
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        k = key.strip().lower()
        v = val.strip()
        if v in (">", ">-", ">+", "|", "|-", "|+"):
            block_key, block_style = k, v
            continue
        v = v.strip('"').strip("'")
        if k and v:
            meta[k] = v
    flush_block()
    body = "\n".join(lines[end + 1:]).strip()
    return meta, body


def skill_roots(workspace: Path, *,
                config_root: Path | None = None) -> list[tuple[Path, str]]:
    """Skill roots in precedence order (first definition of a name wins).

    Monti reads the cross-harness Agent Skills locations alongside its own,
    so a skill written for Claude Code, Codex, Cursor, or opencode works
    unchanged: workspace `.monti/skills`, `.agents/skills` walking up to the
    repo root, the other workspace harness dirs, then the global/config dirs
    (`~/.config/model-router/skills`, `~/.agents/skills`, `~/.claude/skills`, …).
    """
    cfg = config_root or _config_root()
    ws = workspace.resolve()
    repo = _repo_root(ws)
    ancestors: list[Path] = []
    cur = ws
    while True:
        ancestors.append(cur)
        if cur == repo or cur.parent == cur:
            break
        cur = cur.parent

    home = Path.home()
    roots: list[tuple[Path, str]] = [
        (ws / ".monti" / "skills", ".monti/skills"),
    ]
    roots.extend((d / ".agents" / "skills", ".agents/skills") for d in ancestors)
    roots.extend([
        (ws / ".claude" / "skills", ".claude/skills"),
        (ws / ".codex" / "skills", ".codex/skills"),
        (ws / ".cursor" / "skills", ".cursor/skills"),
        (ws / ".opencode" / "skills", ".opencode/skills"),
        (ws / ".gemini" / "skills", ".gemini/skills"),
        (ws / ".github" / "skills", ".github/skills"),
        (cfg / "skills", "model-router skills"),
        (home / ".agents" / "skills", "~/.agents/skills"),
        (home / ".claude" / "skills", "~/.claude/skills"),
        (home / ".codex" / "skills", "~/.codex/skills"),
        (home / ".cursor" / "skills", "~/.cursor/skills"),
        (home / ".config" / "opencode" / "skills", "~/.config/opencode/skills"),
        (home / ".gemini" / "skills", "~/.gemini/skills"),
    ])
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        roots.append((Path(codex_home).expanduser() / "skills", "$CODEX_HOME/skills"))
    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_dir:
        roots.append((Path(claude_dir).expanduser() / "skills", "$CLAUDE_CONFIG_DIR/skills"))

    seen: set[Path] = set()
    unique: list[tuple[Path, str]] = []
    for root, label in roots:
        try:
            key = root.resolve()
        except OSError:
            key = root
        if key in seen:
            continue
        seen.add(key)
        unique.append((root, label))
    return unique


def _skill_dirs_in_root(root: Path) -> list[Path]:
    """Skill dirs under a skills root: immediate children holding SKILL.md.

    One extra level is accepted for category-grouped collections
    (`skills/<category>/<skill>/SKILL.md`); dirs below a skill are not
    searched for more skills, matching the Agent Skills layout.
    """
    if not root.is_dir():
        return []
    found: list[Path] = []
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []
    for child in children:
        if (child / "SKILL.md").is_file():
            found.append(child)
            continue
        try:
            grandchildren = sorted(p for p in child.iterdir() if p.is_dir())
        except OSError:
            continue
        found.extend(g for g in grandchildren if (g / "SKILL.md").is_file())
    return found


def _skill_manual_only(skill_dir: Path, meta: dict[str, str]) -> bool:
    def truthy(value: str) -> bool:
        return value.strip().strip('"').strip("'").lower() in ("true", "yes", "1")

    if truthy(meta.get("disable-model-invocation", "")):
        return True
    if truthy(meta.get("disable_model_invocation", "")):
        return True
    if meta.get("user-invocable", "").strip().strip('"').strip("'").lower() == "false":
        return True
    # Codex UI metadata: agents/openai.yaml may set allow_implicit_invocation: false.
    policy = skill_dir / "agents" / "openai.yaml"
    try:
        text = policy.read_text(encoding="utf-8") if policy.is_file() else ""
    except OSError:
        return False
    return bool(re.search(r"allow_implicit_invocation\s*:\s*false", text, re.I))


def _skill_info(skill_dir: Path, source: str) -> SkillInfo | None:
    skill_file = skill_dir / "SKILL.md"
    try:
        raw = skill_file.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, body = _parse_frontmatter(raw)
    name = meta.get("name") or skill_dir.name
    desc = meta.get("description") or (
        body.splitlines()[0].lstrip("# ").strip() if body else ""
    )
    return SkillInfo(
        name=name,
        description=desc[:200],
        path=skill_file.resolve(),
        source=source,
        allowed_tools=meta.get("allowed-tools", ""),
        manual_only=_skill_manual_only(skill_dir, meta),
    )


def discover_skills(workspace: Path, *, config_root: Path | None = None) -> list[SkillInfo]:
    """Discover Agent Skills from Monti and cross-harness skills roots."""
    found: dict[str, SkillInfo] = {}
    seen_paths: set[Path] = set()
    for root, label in skill_roots(workspace, config_root=config_root):
        for skill_dir in _skill_dirs_in_root(root):
            info = _skill_info(skill_dir, label)
            if info is None or info.path in seen_paths:
                continue
            seen_paths.add(info.path)
            found.setdefault(info.name.lower(), info)
    return [found[k] for k in sorted(found)]


def format_skills_prompt(skills: list[SkillInfo]) -> str:
    if not skills:
        return ""
    lines = [
        "Available skills (call load_skill with a name when one clearly "
        "matches the task; names are exact):"
    ]
    for skill in skills:
        desc = f" — {skill.description}" if skill.description else ""
        tag = f" [{skill.source}]" if skill.source else ""
        manual = " [manual only: use /skill, do not invoke implicitly]" if skill.manual_only else ""
        lines.append(f"- {skill.name}{tag}{manual}{desc}")
    return "\n".join(lines)


def find_skill(workspace: Path, name: str, *,
               config_root: Path | None = None) -> SkillInfo | None:
    """Exact (case-insensitive) skill lookup by frontmatter name or dir name."""
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    for skill in discover_skills(workspace, config_root=config_root):
        if skill.name.lower() == wanted or skill.path.parent.name.lower() == wanted:
            return skill
    return None


def load_skill_content(workspace: Path, name: str, *,
                       config_root: Path | None = None,
                       max_chars: int = SKILL_CONTENT_LIMIT) -> str:
    """Load a skill's instructions (the `load_skill` tool implementation).

    Returns the SKILL.md body plus the skill directory and its bundled files
    so the model can read referenced material on demand (progressive
    disclosure) instead of having everything inlined up front.
    """
    info = find_skill(workspace, name, config_root=config_root)
    if info is None:
        available = discover_skills(workspace, config_root=config_root)
        names = ", ".join(s.name for s in available) or "(none discovered)"
        raise ValueError(f"unknown skill {name!r}; available skills: {names}")
    skill_dir = info.path.parent
    try:
        raw = info.path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read skill {info.name!r}: {exc}") from None
    _meta, body = _parse_frontmatter(raw)

    bundled: list[str] = []
    for dirpath, dirnames, filenames in os.walk(skill_dir):
        dirnames[:] = sorted(
            d for d in dirnames if d not in (".git", "__pycache__"))
        for filename in sorted(filenames):
            if filename == "SKILL.md" and Path(dirpath) == skill_dir:
                continue
            rel = (Path(dirpath) / filename).relative_to(skill_dir).as_posix()
            bundled.append(rel)
            if len(bundled) >= 40:
                break
        if len(bundled) >= 40:
            break

    lines = [
        f"# Skill: {info.name}",
        f"Skill directory: {skill_dir}",
    ]
    if info.allowed_tools:
        lines.append(
            f"This skill requests allowed-tools: {info.allowed_tools} "
            "(a request only — Monti permission rules still apply).")
    if bundled:
        lines.append("Bundled files (read with read_file when needed): "
                     + ", ".join(bundled))
    lines.append("")
    text = body
    if len(text) > max_chars:
        text = text[:max_chars] + (
            f"\n\n[Skill body truncated at {max_chars} chars; "
            f"read the remainder from {info.path} with read_file.]")
    return "\n".join(lines) + "\n\n" + text


def find_skill_dirs(source: Path) -> list[Path]:
    """Skill dirs contained in an install source (file, skill dir, or collection)."""
    source = Path(source).expanduser()
    if source.is_file() and source.name == "SKILL.md":
        return [source.resolve().parent]
    if not source.is_dir():
        return []
    if (source / "SKILL.md").is_file():
        return [source.resolve()]
    return [d.resolve() for d in _skill_dirs_in_root(source)]


def skill_name_for_dir(skill_dir: Path) -> str:
    info = _skill_info(Path(skill_dir), "")
    return info.name if info else Path(skill_dir).name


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
