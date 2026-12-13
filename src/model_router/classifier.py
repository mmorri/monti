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

# Keyword patterns per severity. Matching is word-boundary based (with
# explicit stems like ``integrat\w*``) so substrings inside unrelated words
# — "formatting" in "string-formatting helper" — don't fire a verdict.
# Severity precedence is hard > medium > trivial: a task that mentions both
# a trivial edit and real work is real work, not a trivial edit.
_TRIVIAL_PATTERNS = (
    r"\btypos?\b", r"\b(?:mis)?spell\w*\b", r"\brename\b", r"\bwhitespace\b",
    r"\bformat\b",
    r"\b(?:fix|update|correct|adjust)\b.{0,30}\bcomment\b",
    r"\bnewline\b", r"\bblank lines?\b",
)
_MEDIUM_PATTERNS = (
    r"\bbug\b", r"\bdebug\b", r"\bfailing\b", r"\bimplement\w*\b",
    r"\bintegrat\w*\b", r"\boptimiz\w*\b", r"\bdatabase\b", r"\bauth\b",
    r"\bendpoint\b", r"\bfeature\b", r"\bupgrade\b", r"\bdeprecat\w*\b",
    r"\bcache\b", r"\basync\b", r"\bdeterministic\b", r"\boff-by-one\b",
    r"\bretries\b", r"\bretry\b.{0,25}\b(?:backoff|logic|mechanism|policy|with)\b",
    r"\bbackoff\b", r"\bupload\w*\b",
)
_HARD_PATTERNS = (
    r"\b(?:re)?design\w*\b", r"\brefactor\w*\b", r"\barchitect\w*\b",
    r"\brace condition\b", r"\bdeadlock\w*\b", r"\bdistributed\b",
    r"\bmigrat\w*\b", r"\bsecurity\b", r"\bconcurren\w*\b",
    r"\bperformance regression\b",
)

_TRIVIAL = tuple(re.compile(p) for p in _TRIVIAL_PATTERNS)
_MEDIUM = tuple(re.compile(p) for p in _MEDIUM_PATTERNS)
_HARD = tuple(re.compile(p) for p in _HARD_PATTERNS)


def _matches_any(patterns: tuple[re.Pattern, ...], lowered: str) -> bool:
    return any(p.search(lowered) for p in patterns)


def _keyword_verdict(lowered: str) -> str | None:
    """Strongest severity signal in the text, or None when no keyword fires."""
    if _matches_any(_HARD, lowered):
        return "hard"
    if _matches_any(_MEDIUM, lowered):
        return "medium"
    if _matches_any(_TRIVIAL, lowered):
        return "trivial"
    return None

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
    verdict = _keyword_verdict(body.lower())
    if verdict is not None:
        return verdict
    if len(body) > 4000:
        return "hard"
    return "easy"


def heuristic_confident(text: str) -> str | None:
    """Verdict when local rules are enough — skip the flash model call.

    Returns None when the turn is ambiguous and a model judge may help.
    """
    body = _body(text)
    verdict = _keyword_verdict(body.lower())
    if verdict is not None:
        return verdict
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
