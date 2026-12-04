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
    ("/permissions", "show active sandbox & permission policy"),
    ("/allow", "grant session permission: action(target)"),
    ("/status", "show mode, wallet, effort, and ready models"),
    ("/clear", "clear conversation history"),
    ("/help", "show commands & shortcuts"),
    ("/exit", "quit Monti"),
)


def match_slash_commands(text: str) -> list[tuple[str, str]]:
    """Return matching (command, description) rows while typing a /command.

    Returns empty once the user adds a space (typing arguments) or when the
    input does not start with '/'. Prefix matches come before substring hits.
    """
    raw = (text or "")
    if not raw.startswith("/") or any(ch.isspace() for ch in raw):
        return []
    needle = raw.lower()
    if needle == "/":
        return list(SLASH_COMMANDS)
    prefix = [item for item in SLASH_COMMANDS if item[0].startswith(needle)]
    needle_word = needle[1:]
    if len(needle_word) < 2:
        return prefix
    contains = [
        item for item in SLASH_COMMANDS
        if item not in prefix and needle_word in item[0][1:]
    ]
    return prefix + contains
