"""Difficulty classifier: heuristic-first, flash model only when unsure.

Cursor Router / Compass-style: prefer a fast local complexity gate, default
to easy (cheap tier), and only call a subscription flash model when the
heuristic is ambiguous. Every classification is logged.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

PROMPT = (
    "Rate the user's request difficulty as exactly one word: "
    "trivial, easy, medium, or hard. "
    "Default to easy for ordinary questions and small edits. "
    "Use medium for multi-step coding work; hard for architecture, "
    "refactors, or concurrency. Reply with that one word only."
)
TASK_LIMIT = 2000
# Skip the flash round-trip for short turns — heuristic is enough.
HEURISTIC_ONLY_MAX_CHARS = 240

_TRIVIAL = ("typo", "rename", "fix comment", "format", "whitespace", "spelling")
_MEDIUM = ("bug", "debug", "failing test", "implement", "integrat", "optimiz",
           "database", "auth", "endpoint", "feature", "upgrade", "deprecat")
_HARD = ("design", "refactor", "architect", "race condition", "deadlock",
         "distributed", "migration", "security", "concurrency", "performance regression")

_CHITCHAT = re.compile(
    r"(?is)^\s*(?:user:\s*)?"
    r"(?:hi|hello|hey|thanks|thank you|ok|okay|yes|no|yep|nope|"
    r"are you\b|what(?:'s| is) your\b|who are you\b|how are you\b|"
    r"good (?:morning|afternoon|evening)|ready\??|"
    r"ping|test|status)\b"
)

_VERDICTS = ("trivial", "easy", "medium", "hard")


@dataclass
class Classification:
    verdict: str
    latency_ms: int
    source: str  # "model" | "heuristic" | "manual"


def _body(text: str) -> str:
    return re.sub(r"(?im)^(system|user|assistant|developer|tool):\s*", "", text).strip()


def heuristic_classify(text: str) -> str:
    """Full heuristic path; default is easy (cheap / everyday)."""
    body = _body(text)
    lowered = body.lower()
    if any(keyword in lowered for keyword in _HARD):
        return "hard"
    if any(keyword in lowered for keyword in _TRIVIAL):
        return "trivial"
    if any(keyword in lowered for keyword in _MEDIUM):
        return "medium"
    if len(body) > 4000:
        return "hard"
    if len(body) <= 160 and (
            _CHITCHAT.match(body)
            or (body.endswith("?") and len(body) < 80
                and not any(k in lowered for k in _MEDIUM + _HARD))):
        return "easy"
    return "easy"


def heuristic_confident(text: str) -> str | None:
    """Verdict when local rules are enough — skip the flash model call.

    Returns None when the turn is ambiguous and a model judge may help.
    """
    body = _body(text)
    lowered = body.lower()
    if any(keyword in lowered for keyword in _HARD):
        return "hard"
    if any(keyword in lowered for keyword in _TRIVIAL):
        return "trivial"
    if any(keyword in lowered for keyword in _MEDIUM):
        return "medium"
    if len(body) > 4000:
        return "hard"
    if len(body) <= HEURISTIC_ONLY_MAX_CHARS:
        # Short / chitchat / ordinary questions: default easy, no round-trip.
        return "easy"
    return None


def parse_verdict(raw: str) -> str | None:
    match = re.search(r"\b(trivial|easy|medium|hard)\b", raw.strip().lower())
    return match.group(1) if match else None


class Classifier:
    def __init__(self, model_fn: Callable[[str], str] | None = None,
                 log_fn: Callable[[dict], None] | None = None,
                 meta_fn: Callable[[], dict] | None = None):
        # model_fn(task_excerpt) -> raw verdict text; raises on failure.
        self.model_fn = model_fn
        self.log_fn = log_fn or (lambda _record: None)
        # Optional extra fields for classifications.jsonl (wallet, raw, error).
        self.meta_fn = meta_fn or (lambda: {})

    def classify(self, task: str) -> Classification:
        started = time.time()
        excerpt = task[:TASK_LIMIT]
        # Compass-style gate: trust local rules when confident (fast path).
        confident = heuristic_confident(task)
        if confident is not None:
            verdict, source = confident, "heuristic"
        elif self.model_fn is not None:
            verdict, source = "easy", "heuristic"
            try:
                parsed = parse_verdict(self.model_fn(excerpt))
                if parsed:
                    verdict, source = parsed, "model"
                else:
                    verdict = heuristic_classify(task)
            except Exception:
                verdict = heuristic_classify(task)
        else:
            verdict, source = heuristic_classify(task), "heuristic"
        latency_ms = int((time.time() - started) * 1000)
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "verdict": verdict,
            "latency_ms": latency_ms,
            "source": source,
        }
        try:
            extra = self.meta_fn() or {}
        except Exception:  # noqa: BLE001 — logging must not break routing
            extra = {}
        for key, value in extra.items():
            if value is not None and key not in record:
                record[key] = value
        self.log_fn(record)
        return Classification(verdict=verdict, latency_ms=latency_ms, source=source)
