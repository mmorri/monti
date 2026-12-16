"""Transcript block helpers (no Textual import — unit-testable)."""

from __future__ import annotations

import re
from typing import Literal

BlockKind = Literal["user", "paste", "assistant", "tool", "system", "error"]

TOOL_PREVIEW_CHARS = 400

# Known API IDs → readable product labels for the right rail.
_DISPLAY_NAMES: dict[str, str] = {
    "glm-5.4": "GLM 5.4",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "glm-5.3-flashx": "GLM 5.3 FlashX",
    "glm-5.3": "GLM 5.3",
    "kimi-for-coding-highspeed": "Kimi Fast",
    "kimi-for-coding": "Kimi Coding",
    "k3": "Kimi K3",
    "k3-256k": "Kimi K3",
    "kimi-k3": "Kimi K3",
    "claude-haiku-4-5": "Haiku 4.5",
    "claude-haiku-4.5": "Haiku 4.5",
    "claude-haiku-5-5": "Haiku 5.5",
    "claude-haiku-5.5": "Haiku 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-sonnet-5.5": "Sonnet 5.5",
    "claude-opus-5-5": "Opus 5.5",
    "claude-opus-5.5": "Opus 5.5",
    "claude-fable-5-1": "Fable 5.1",
    "claude-fable-5.1": "Fable 5.1",
    "claude-fable-5-1-medium": "Fable 5.1",
    "claude-fable-5-2": "Fable 5.2",
    "claude-fable-5.2": "Fable 5.2",
    "muse-spark-1.3": "Spark 1.3",
    "muse-spark-1.3-contributor": "Spark 1.3",
    "muse-wonder-1.0": "Wonder 1.0",
    "muse-wonder-full-1.0": "Wonder Full 1.0",
    "muse-ember-1.0": "Ember 1.0",
    "gpt-6-sol": "GPT 6 Sol",
    "gpt-6.1-sol": "GPT 6.1 Sol",
    "gpt-6-astra": "GPT 6 Astra",
    "gpt-6-luna": "GPT 6 Luna",
    "gpt-5-5-medium": "GPT 5.5",
    "gpt-5-5-low": "GPT 5.5",
    "gpt-5-5-high": "GPT 5.5",
    "gpt-5-5-max": "GPT 5.5",
    "swe-2-flash": "SWE 2 Flash",
}

# Display-only SKU trims (not effort levels — see model_router.models).
_SKU_SUFFIXES = (
    "-contributor",
    "-highspeed",
    "-lightning",
)

_VENDOR_PREFIXES = ("claude-", "muse-", "openai-")

_ACRONYMS = frozenset({"glm", "gpt", "kimi", "k3", "ai"})


def classify_prompt(text: str, *, pasted: bool = False) -> BlockKind:
    """Typed composer input vs clipboard paste."""
    return "paste" if pasted else "user"


def tool_preview(result: str, limit: int = TOOL_PREVIEW_CHARS) -> str:
    text = (result or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def short_model(model: str) -> str:
    """Readable product label for a provider model id."""
    from ..models import family_id

    raw = (model or "").strip()
    if not raw:
        return ""
    known = _DISPLAY_NAMES.get(raw.lower())
    if known:
        return known
    fam = family_id(raw)
    known = _DISPLAY_NAMES.get(fam.lower())
    if known:
        return known
    return _heuristic_label(fam or raw)


def _heuristic_label(model: str) -> str:
    """Fallback when an id is not in the display map."""
    raw = model.strip()
    lowered = raw.lower()
    for suffix in _SKU_SUFFIXES:
        if lowered.endswith(suffix):
            raw = raw[: -len(suffix)]
            lowered = raw.lower()
            break
    for prefix in _VENDOR_PREFIXES:
        if lowered.startswith(prefix):
            raw = raw[len(prefix):]
            lowered = raw.lower()
            break
    # Drop subscription-sku filler: kimi-for-coding → kimi
    lowered = re.sub(r"-for-coding$", "", lowered)
    raw = lowered
    # Version pairs: haiku-4-5 → haiku-4.5 (keep real decimals intact)
    raw = re.sub(r"(?<=\d)-(?=\d(?:$|[^0-9.]))", ".", raw)
    parts = [p for p in raw.replace("_", "-").split("-") if p]
    pretty = []
    for part in parts:
        if part.lower() in _ACRONYMS:
            pretty.append(part.upper())
        elif re.fullmatch(r"\d+(?:\.\d+)?", part):
            pretty.append(part)
        else:
            pretty.append(part[:1].upper() + part[1:])
    # K3 / single-letter SKUs look better with a family hint when alone.
    if len(pretty) == 1 and pretty[0].upper() == "K3":
        return "Kimi K3"
    return " ".join(pretty)


# Friendly subscription names for the wallet rail (ids stay lowercase in code).
_WALLET_NAMES = {
    "zai": "Z.ai",
    "kimi": "Kimi",
    "anthropic": "Anthropic",
    "muse": "Muse",
    "openai": "OpenAI",
    "copilot": "Copilot",
    "xai": "xAI",
    "windsurf": "Windsurf",
    "cursor": "Cursor",
}


def wallet_label(provider: str) -> str:
    return _WALLET_NAMES.get((provider or "").lower(), provider or "—")


def format_wallet(provider: str, *, position: int | None = None,
                  total: int | None = None, hint: bool = False,
                  all_providers: list[str] | None = None) -> str:
    """Vertical checklist of subscriptions; ● marks the active one."""
    del position, total, hint
    providers = list(all_providers or [])
    current = (provider or "").lower()
    if not providers and provider:
        providers = [provider]
    if not providers:
        return "—"
    lines = []
    for pid in providers:
        mark = "●" if pid.lower() == current else "○"
        lines.append(f"{mark} {wallet_label(pid)}")
    return "\n".join(lines)


def format_model(model: str) -> str:
    return short_model(model) or "—"


def _compact_count(value: int) -> str:
    n = int(value or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.0f}k"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_duration(seconds: float) -> str:
    """Compact countdown: 45s · 12m · 2h05m · 3d2h."""
    total = int(seconds or 0)
    if total <= 0:
        return "now"
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        hours, minutes = divmod(total, 3600)
        minutes //= 60
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    days, rem = divmod(total, 86400)
    return f"{days}d{rem // 3600}h"


def format_rate_window(window: dict, now_ts: float) -> str:
    """One provider-reported quota window, e.g. '5h: 38% used · resets in 2h41m'."""
    label = str(window.get("label") or "quota")
    parts: list[str] = []
    percent = window.get("percent_used")
    remaining, limit = window.get("remaining"), window.get("limit")
    if percent is not None:
        parts.append(f"{float(percent):.0f}% used")
    elif remaining is not None and limit is not None:
        parts.append(f"{int(remaining):,}/{int(limit):,} left")
    elif remaining is not None:
        parts.append(f"{int(remaining):,} left")
    delta: float | None = None
    if window.get("reset_at") is not None:
        delta = float(window["reset_at"]) - now_ts
    elif window.get("reset_after_s") is not None:
        delta = float(window["reset_after_s"])
    if delta is not None and delta > 0:
        parts.append(f"resets in {format_duration(delta)}")
    return f"{label}: " + " · ".join(parts) if parts else label


def format_quota_lines(providers: list[str], current: str | None,
                       usage: dict, snapshots: dict,
                       now_ts: float | None = None) -> str:
    """Right-rail quota section for the active subscription.

    The current wallet gets its provider-reported windows (when the gateway
    captured any) plus locally observed burn; other wallets compress to one
    line of observed tokens. `usage` maps provider -> (tokens, requests)
    (a bare token int also works).
    """
    import time as _time

    if not providers:
        return "—"
    now = _time.time() if now_ts is None else now_ts
    current_id = (current or "").lower()
    if current_id not in {p.lower() for p in providers}:
        current_id = providers[0].lower()

    def usage_of(pid: str) -> tuple[int, int]:
        raw = (usage or {}).get(pid, (0, 0))
        if isinstance(raw, (tuple, list)):
            tokens = int(raw[0]) if raw else 0
            requests = int(raw[1]) if len(raw) > 1 else 0
            return tokens, requests
        return int(raw or 0), 0

    lines: list[str] = []
    others: list[str] = []
    for pid in providers:
        label = wallet_label(pid)
        tokens, requests = usage_of(pid)
        if pid.lower() == current_id:
            lines.append(f"● {label}")
            windows = ((snapshots or {}).get(pid) or {}).get("windows") or []
            for win in windows[:2]:
                lines.append(f"  {format_rate_window(win, now)}")
            if tokens or requests:
                lines.append(f"  local: {_compact_count(tokens)} tok · {requests} req")
            elif not windows:
                lines.append("  no quota reported yet")
        else:
            seg = f"○ {label}"
            if tokens:
                seg += f" {_compact_count(tokens)} tok"
            others.append(seg)
    if others:
        lines.append("  ".join(others))
    return "\n".join(lines)


def format_task_rail(tasks: list[dict]) -> str:
    """Compact open-task lines for the right rail."""
    if not tasks:
        return "none"
    lines: list[str] = []
    for task in tasks:
        if task.get("status") not in ("pending", "in_progress"):
            continue
        mark = ">" if task.get("status") == "in_progress" else " "
        content = str(task.get("content") or "")
        if len(content) > 42:
            content = content[:41] + "…"
        lines.append(f"[{mark}] {content}")
        if len(lines) >= 8:
            break
    done = sum(1 for task in tasks if task.get("status") == "completed")
    if done:
        lines.append(f"{done} done")
    return "\n".join(lines) or "none"


def mark_current_wallet(summary_parts: list[str], current: str | None) -> str:
    """Kept for /status text; rail tiers no longer use comma lists."""
    if not summary_parts:
        return ""
    if current is None:
        return ", ".join(summary_parts)
    return ", ".join(
        f"›{part}" if part == current else part for part in summary_parts)


# Interactive slash commands shown in the TUI autocomplete popup.
SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/models", "choose model (scrollable picker)"),
    ("/effort", "set effort level (low / medium / high / max)"),
    ("/wallet", "choose or rotate subscription wallet"),
    ("/mode", "set routing mode (auto / everyday / moderate / high / very-high)"),
    ("/plan", "toggle read-only Plan mode (Shift+Tab)"),
    ("/compact", "summarize older turns to free context"),
    ("/undo", "rewind last turn & restore edited files"),
    ("/sessions", "resume a saved session"),
    ("/skills", "list available Agent Skills"),
    ("/skill", "load a skill by name, then run a task"),
    ("/tasks", "show the session task list"),
    ("/mcp", "show connected MCP servers & tools"),
    ("/trust", "approve this workspace's current hooks & MCP config"),
    ("/permissions", "show active sandbox & permission policy"),
    ("/allow", "grant session permission: action(target)"),
    ("/status", "show mode, wallet, effort, context, and models"),
    ("/clear", "clear conversation history"),
    ("/help", "show commands & shortcuts"),
    ("/exit", "quit Monti"),
)


def match_slash_commands(
    text: str,
    *,
    extra_commands: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Return matching (command, description) rows while typing a /command.

    Returns empty once the user adds a space (typing arguments) or when the
    input does not start with '/'. Prefix matches come before substring hits.
    """
    raw = (text or "")
    if not raw.startswith("/") or any(ch.isspace() for ch in raw):
        return []
    catalog = list(SLASH_COMMANDS) + list(extra_commands or [])
    needle = raw.lower()
    if needle == "/":
        return catalog
    prefix = [item for item in catalog if item[0].startswith(needle)]
    needle_word = needle[1:]
    if len(needle_word) < 2:
        return prefix
    contains = [
        item for item in catalog
        if item not in prefix and needle_word in item[0][1:]
    ]
    return prefix + contains


def extract_at_token(text: str) -> tuple[int, str] | None:
    """Return `(start_index, needle)` if text ends with an `@path` token."""
    raw = text or ""
    if not raw or raw[-1].isspace():
        return None
    # Find last whitespace boundary.
    idx = len(raw) - 1
    while idx > 0 and not raw[idx - 1].isspace():
        idx -= 1
    token = raw[idx:]
    if not token.startswith("@"):
        return None
    return idx, token[1:]


def match_workspace_files(workspace, needle: str, *, limit: int = 12) -> list[str]:
    """Fast prefix/substring match of workspace files for `@file` completion."""
    import os
    from pathlib import Path

    root = Path(workspace).resolve()
    q = (needle or "").strip().lower()
    skip = {".git", ".aws", ".codex", ".agents", "node_modules", "__pycache__", "venv", ".venv"}
    hits_prefix: list[str] = []
    hits_sub: list[str] = []
    for directory, subdirs, names in os.walk(root, onerror=lambda _e: None):
        subdirs[:] = sorted(d for d in subdirs if d not in skip and not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            rel = (Path(directory) / name).relative_to(root).as_posix()
            low = rel.lower()
            if not q or low.startswith(q) or name.lower().startswith(q):
                hits_prefix.append(rel)
            elif q in low:
                hits_sub.append(rel)
            if len(hits_prefix) >= limit * 2:
                return hits_prefix[:limit]
    return (hits_prefix + hits_sub)[:limit]


def format_diff_rich(text: str):
    """Colorize unified diff lines (+ green, - red, @@ teal) into a Rich Text."""
    from rich.text import Text

    out = Text(no_wrap=False)
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if line.startswith(("+++ ", "--- ")):
            style = "bold #c5cbd3"
        elif line.startswith("@@"):
            style = "bold #5ec4b0"
        elif line.startswith("+"):
            style = "#7bd88f"
        elif line.startswith("-"):
            style = "#e07a7a"
        else:
            style = ""
        out.append(line, style=style)
        if i + 1 < len(lines):
            out.append("\n")
    return out
