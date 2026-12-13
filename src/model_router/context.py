"""Context window budgeting, tool-output pruning, and /compact summarization."""

from __future__ import annotations

from collections.abc import Callable

# Approximate context windows (tokens) by model family prefix.
_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("muse-spark", 1_000_000),
    ("muse-wonder", 1_000_000),
    ("gemini-", 1_000_000),
    ("gpt-6", 400_000),
    ("gpt-5", 256_000),
    ("k3-256k", 256_000),
    ("k3", 256_000),
    ("kimi-", 256_000),
    ("claude-", 200_000),
    ("glm-", 200_000),
    ("grok-", 256_000),
    ("swe-", 200_000),
    ("deepseek-", 128_000),
    ("gpt-4", 128_000),
)

DEFAULT_CONTEXT_WINDOW = 200_000
AUTO_COMPACT_RATIO = 0.80
PRUNE_TOOL_CHARS = 1600
KEEP_RECENT_MESSAGES = 6

COMPACT_PROMPT = (
    "Summarize the conversation above into a concise, actionable handoff for "
    "continuing the coding task. Include: (1) the user's goal and constraints, "
    "(2) key files inspected and exact changes already made, (3) commands/tests "
    "run and their outcomes, (4) remaining open work or decisions. Be terse "
    "and factual; omit raw file dumps."
)


def context_window_for(model: str | None) -> int:
    """Return estimated context window (tokens) for a model id."""
    m = (model or "").strip().lower()
    for prefix, limit in _CONTEXT_WINDOWS:
        if m.startswith(prefix):
            return limit
    return DEFAULT_CONTEXT_WINDOW


def _msg_chars(msg: dict) -> int:
    total = 16  # role / framing overhead
    content = msg.get("content")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                total += len(str(item.get("text") or ""))
                if item.get("type") == "image_url":
                    total += 4000  # rough image token equivalent
            else:
                total += len(str(item))
    for call in msg.get("tool_calls") or []:
        fn = call.get("function") or {}
        total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or "")) + 24
    return total


def estimate_tokens(messages: list[dict]) -> int:
    """Fast heuristic token estimate (~3.8 chars/token + message framing)."""
    chars = sum(_msg_chars(m) for m in messages)
    return max(0, int(chars / 3.8))


def format_context_usage(tokens: int, window: int) -> str:
    """Compact rail display, e.g. '14k / 200k (7%)'."""
    def _k(n: int) -> str:
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 1_000:
            return f"{n // 1_000}k"
        return str(n)

    pct = min(100, int(round((tokens / max(1, window)) * 100)))
    return f"{_k(tokens)} / {_k(window)} ({pct}%)"


def prune_stale_tool_outputs(
    messages: list[dict],
    *,
    keep_recent: int = KEEP_RECENT_MESSAGES,
    max_chars: int = PRUNE_TOOL_CHARS,
) -> int:
    """Truncate old large tool outputs in place to reclaim context cheaply.

    Returns the number of pruned tool messages.
    """
    if len(messages) <= keep_recent + 1:
        return 0
    cutoff = len(messages) - keep_recent
    pruned = 0
    for idx in range(1, cutoff):
        msg = messages[idx]
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if isinstance(content, str) and len(content) > max_chars:
            head = content[: max_chars // 2].rstrip()
            omitted = len(content) - len(head)
            msg["content"] = (
                f"{head}\n[... {omitted} chars of earlier tool output pruned ...]"
            )
            pruned += 1
    return pruned


def _fallback_summary(older: list[dict]) -> str:
    """Deterministic local summary when no model summarizer is available."""
    lines = ["Earlier conversation summary (local fallback):"]
    for msg in older:
        role = msg.get("role") or ""
        if role == "user":
            text = str(msg.get("content") or "").strip().replace("\n", " ")
            if text:
                lines.append(f"- User: {text[:240]}")
        elif role == "assistant":
            text = str(msg.get("content") or "").strip().replace("\n", " ")
            calls = [
                (c.get("function") or {}).get("name", "")
                for c in (msg.get("tool_calls") or [])
            ]
            if text:
                lines.append(f"- Assistant: {text[:240]}")
            elif calls:
                lines.append(f"- Assistant ran tools: {', '.join(calls)}")
    return "\n".join(lines[-24:])


def _safe_tail_start(messages: list[dict], keep_recent: int) -> int:
    """Pick a cut point that does not split an assistant tool_call from its tool results."""
    start = max(1, len(messages) - keep_recent)
    # Walk backward if we landed on a 'tool' message or an assistant tool_call
    # whose matching results follow, so the kept tail starts on a clean user turn
    # or standalone assistant turn.
    while start > 1 and messages[start].get("role") == "tool":
        start -= 1
    if start > 1 and messages[start].get("role") == "assistant" and messages[start].get("tool_calls"):
        # Include the triggering user message if right before it.
        if start > 1 and messages[start - 1].get("role") == "user":
            start -= 1
    return start


def compact_messages(
    messages: list[dict],
    summarize_fn: Callable[[list[dict]], str] | None = None,
    *,
    keep_recent: int = KEEP_RECENT_MESSAGES,
) -> tuple[list[dict], int, int]:
    """Compact older turns into a structured handoff summary.

    Returns `(new_messages, before_tokens, after_tokens)`.
    """
    before = estimate_tokens(messages)
    if len(messages) <= keep_recent + 2:
        return list(messages), before, before

    system = messages[0]
    tail_start = _safe_tail_start(messages, keep_recent)
    if tail_start <= 1:
        return list(messages), before, before

    older = messages[1:tail_start]
    tail = messages[tail_start:]

    summary = ""
    if callable(summarize_fn):
        try:
            prompt_msgs = [
                {"role": "system", "content": "You compress coding agent transcripts accurately."},
                *older,
                {"role": "user", "content": COMPACT_PROMPT},
            ]
            summary = (summarize_fn(prompt_msgs) or "").strip()
        except Exception:  # noqa: BLE001 — fall back deterministically
            summary = ""
    if not summary:
        summary = _fallback_summary(older)

    compacted = [
        system,
        {
            "role": "user",
            "content": "[Compacted conversation summary]\n" + summary,
        },
        {
            "role": "assistant",
            "content": "Understood — continuing from the compacted context.",
        },
        *tail,
    ]
    after = estimate_tokens(compacted)
    return compacted, before, after
