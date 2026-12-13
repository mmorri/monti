"""Routing policy: modes, verdict mapping, weak-first-escalate sessions."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from . import VIRTUAL_MODELS
from .classifier import Classification, Classifier
from .config import MODES, TIERS, RouterConfig, Tier

MODEL_TO_MODE = {
    "router-auto": "auto",
    "router-everyday": "everyday-only",
    "router-moderate": "moderate-only",
    "router-high": "high-only",
    "router-very-high": "very-high-only",
}

# Classifier verdict -> entry rung. Cursor Router-style: default cheap
# (easy/trivial → everyday); only step up when the turn looks demanding.
VERDICT_TO_TIER = {
    "trivial": "everyday",
    "easy": "everyday",
    "medium": "moderate",
    "hard": "very_high",
}

# Pinned mode -> (tier, synthetic verdict). Verdicts stay human-readable in logs.
PINNED_MODES = {
    "everyday-only": ("everyday", "easy"),
    "moderate-only": ("moderate", "medium"),
    "high-only": ("high", "medium"),
    "very-high-only": ("very_high", "hard"),
}


@dataclass
class Route:
    tier: str  # entry rung: one of TIERS
    candidate: Tier  # chosen pool entry (provider + model)
    candidate_index: int  # position in the tier pool
    mode: str
    verdict: str
    escalated: bool = False


def _message_text(msg: dict) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    return ""


def task_text(messages: list[dict]) -> str:
    """Role-prefixed transcript (escalation signals, debugging)."""
    parts: list[str] = []
    for msg in messages:
        parts.append(f"{msg.get('role', '')}: {_message_text(msg)}")
    return "\n".join(parts)


def latest_user_text(messages: list[dict]) -> str:
    """Bare text of the latest user turn — what the orchestrator classifies.

    Excludes system/developer prompts so the free flash judge is not polluted
    by the agent preamble.
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _message_text(msg)
    return ""


class EscalationTracker:
    """Per-session failure counting for weak-first-escalate (Switchyard auto-esc).

    Sessions are capped: the oldest idle session state is evicted so a
    long-running proxy does not grow without bound.
    """

    MAX_SESSIONS = 1024

    def __init__(self, config: RouterConfig):
        self.config = config
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}

    def _state_unlocked(self, session: str) -> dict:
        state = self._sessions.pop(session, None) or {"errors": 0, "escalated": False}
        self._sessions[session] = state  # refresh recency order
        while len(self._sessions) > self.MAX_SESSIONS:
            oldest = next(iter(self._sessions))
            self._sessions.pop(oldest)
        return state

    def state_for(self, session: str) -> dict:
        with self._lock:
            return self._state_unlocked(session)

    def clear_session(self, session: str) -> None:
        with self._lock:
            self._sessions.pop(session, None)

    def observe_request(self, session: str | None, messages: list[dict]) -> bool:
        """Count trailing tool errors + explicit signals. Returns escalated."""
        if not session:
            return False
        with self._lock:
            state = self._state_unlocked(session)
            if state["escalated"]:
                return True
            errors = _trailing_tool_errors(messages)
            if errors:
                state["errors"] = errors
            else:
                state["errors"] = 0
            if state["errors"] >= self.config.escalation.tool_error_threshold:
                state["escalated"] = True
            text = task_text(messages[-3:]).lower()
            if any(sig in text for sig in self.config.escalation.signals):
                state["escalated"] = True
            return state["escalated"]


def _trailing_tool_errors(messages: list[dict]) -> int:
    count = 0
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            continue
        if msg.get("role") != "tool":
            break
        content = msg.get("content", "")
        text = content if isinstance(content, str) else repr(content)
        lowered = text.lower()
        if "error" in lowered or "failed" in lowered or "failure" in lowered:
            count += 1
            continue
        break
    return count


def _normalize_mode(raw: str) -> str:
    """Canonical mode spelling: 'very_high-only' <-> 'very-high-only'."""
    normalized = raw.strip().lower().replace("_", "-")
    if normalized.endswith("-only"):
        tier_part = normalized[: -len("-only")].replace("-", "_")
        for tier in TIERS:
            if tier_part == tier:
                return tier.replace("_", "-") + "-only"
    return normalized


class Router:
    def __init__(self, config: RouterConfig, classifier: Classifier,
                 tracker: EscalationTracker | None = None,
                 wallet_score: Callable[[str], float | None] | None = None):
        self.config = config
        self.classifier = classifier
        self.tracker = tracker or EscalationTracker(config)
        # Optional least-burn-first wallet ranking (Gateway.wallet_score):
        # lower is better, None counts as infinitely burned. Explicit user
        # preference (preferred provider/model) still outranks it.
        self.wallet_score = wallet_score
        # Global preferred subscription (provider id) and preferred model
        # family key (display-label, wallet-agnostic). Model choice sets the
        # family; wallet is chosen as the least-loaded ready subscription
        # that can serve it.
        self._preferred_provider: str | None = None
        self._preferred_model_key: str | None = None
        # Catalog-only pick not present in any tier pool — injected into
        # effective_pool until cleared (/mode or a pooled model selection).
        self._session_pin: Tier | None = None

    # Public preference accessors — agent/TUI/session code should use these
    # instead of poking the privates above.
    @property
    def preferred_provider(self) -> str | None:
        return self._preferred_provider

    @preferred_provider.setter
    def preferred_provider(self, value: str | None) -> None:
        self._preferred_provider = value

    @property
    def preferred_model_key(self) -> str | None:
        return self._preferred_model_key

    @preferred_model_key.setter
    def preferred_model_key(self, value: str | None) -> None:
        self._preferred_model_key = value

    def set_session_pin(self, provider: str, model: str) -> None:
        self._session_pin = Tier(provider, model)

    def clear_session_pin(self) -> None:
        self._session_pin = None

    def resolve_mode(self, model: str, header_mode: str | None) -> str:
        if header_mode:
            normalized = _normalize_mode(header_mode)
            for mode in MODES:
                if _normalize_mode(mode) == normalized:
                    return mode
            raise ValueError(
                f"invalid X-Router-Mode '{header_mode}' (expected one of {MODES})")
        if model in MODEL_TO_MODE:
            return MODEL_TO_MODE[model]
        if model in VIRTUAL_MODELS:
            return self.config.default_mode
        return self.config.default_mode

    def tier_for_mode(self, mode: str) -> str | None:
        """Tier pinned by a mode, or None when the mode routes dynamically."""
        normalized = _normalize_mode(mode)
        for pinned, (tier, _verdict) in PINNED_MODES.items():
            if _normalize_mode(pinned) == normalized:
                return tier
        return None

    def pinned_verdict(self, mode: str) -> str:
        """Synthetic verdict for a pinned mode (human-readable in logs)."""
        normalized = _normalize_mode(mode)
        for pinned, (_tier, verdict) in PINNED_MODES.items():
            if _normalize_mode(pinned) == normalized:
                return verdict
        raise ValueError(f"not a pinned mode: {mode}")

    def ready_subscriptions(
            self,
            available: Callable[[str], bool] | None = None,
    ) -> list[str]:
        """Every usable subscription, pool order first then any other login."""
        from .providers import REGISTRY

        ordered: list[str] = []
        seen: set[str] = set()
        for tier in TIERS:
            for cand in self.config.tiers.get(tier, []):
                pid = cand.provider
                if pid in seen:
                    continue
                if available is not None and not available(pid):
                    continue
                seen.add(pid)
                ordered.append(pid)
        for pid in REGISTRY:
            if pid in seen:
                continue
            if available is not None and not available(pid):
                continue
            seen.add(pid)
            ordered.append(pid)
        return ordered

    def effective_pool(self, tier: str) -> list[Tier]:
        """Config pool ranked by preferred model family, then subscription.

        A session pin (catalog-only model) is prepended when set so unpooled
        picks still route.
        """
        pool = list(self.config.tiers.get(tier, []))
        model_key = (self._preferred_model_key or "").lower()
        pref_p = self._preferred_provider
        pin = self._session_pin

        def family(model_id: str) -> str:
            # Local import avoids a hard router↔tui cycle at module load.
            from .tui.blocks import short_model
            return short_model(model_id).lower()

        if pin is not None:
            pin_key = family(pin.model)
            # Only inject on the first tier walk rung that matches preference,
            # or on moderate when no preference match exists in pools.
            inject = False
            if model_key and pin_key == model_key:
                inject = True
            elif not model_key and tier == "moderate":
                inject = True
            if inject and pin not in pool:
                pool = [pin] + pool

        if not pool:
            return pool

        def sort_key(item: tuple[int, Tier]) -> tuple[int, int, float, int]:
            index, cand = item
            by_model = 0 if model_key and family(cand.model) == model_key else 1
            by_wallet = 0 if pref_p and cand.provider == pref_p else 1
            score = 0.0
            if self.wallet_score is not None:
                raw = self.wallet_score(cand.provider)
                score = float("inf") if raw is None else float(raw)
            return (by_model, by_wallet, score, index)

        ranked = sorted(enumerate(pool), key=sort_key)
        return [cand for _i, cand in ranked]

    def ready_wallets(
            self, tier: str,
            available: Callable[[str], bool] | None = None,
    ) -> list[tuple[int, Tier]]:
        """(config_index, candidate) for every usable wallet in the tier."""
        pool = self.config.tiers.get(tier, [])
        return [(i, c) for i, c in enumerate(pool)
                if available is None or available(c.provider)]

    def current_subscription(
            self,
            available: Callable[[str], bool] | None = None,
    ) -> tuple[str | None, int, int]:
        """Preferred ready subscription: (provider, 1-based pos, total)."""
        ready = self.ready_subscriptions(available)
        if not ready:
            return None, 0, 0
        pref = self._preferred_provider
        if pref in ready:
            return pref, ready.index(pref) + 1, len(ready)
        return ready[0], 1, len(ready)

    def model_for_subscription(self, provider: str) -> Tier | None:
        """First configured model for a subscription (lowest tier wins)."""
        for tier in TIERS:
            for cand in self.config.tiers.get(tier, []):
                if cand.provider == provider:
                    return cand
        return None

    def current_wallet(
            self, tier: str,
            available: Callable[[str], bool] | None = None,
    ) -> tuple[Tier | None, int | None, int, int]:
        """Preferred ready wallet for a tier: (cand, config_index, pos, total).

        Kept for tier-scoped status; subscription rotate uses
        current_subscription / rotate_subscription instead.
        """
        ready = self.ready_wallets(tier, available)
        if not ready:
            return None, None, 0, 0
        pref = self._preferred_provider
        if pref is not None:
            for pos, (idx, cand) in enumerate(ready, start=1):
                if cand.provider == pref:
                    return cand, idx, pos, len(ready)
        idx, cand = ready[0]
        return cand, idx, 1, len(ready)

    def rotate_subscription(
            self,
            available: Callable[[str], bool] | None = None,
            steps: int = 1,
    ) -> tuple[str | None, int, int]:
        """Advance the preferred subscription across every ready login."""
        ready = self.ready_subscriptions(available)
        if not ready:
            self._preferred_provider = None
            return None, 0, 0
        pref = self._preferred_provider
        cur = ready.index(pref) if pref in ready else 0
        nxt = (cur + steps) % len(ready)
        self._preferred_provider = ready[nxt]
        return self._preferred_provider, nxt + 1, len(ready)

    def rotate_wallet(
            self, tier: str,
            available: Callable[[str], bool] | None = None,
            steps: int = 1,
    ) -> tuple[Tier | None, int | None, int, int]:
        """Advance preferred subscription; return a model for that login.

        `tier` is ignored for the cycle (all subscriptions). Used to pick a
        representative model when the preferred provider is in that pool.
        """
        provider, pos, total = self.rotate_subscription(available, steps)
        if provider is None:
            return None, None, 0, 0
        pool = self.config.tiers.get(tier, [])
        for idx, cand in enumerate(pool):
            if cand.provider == provider and (
                    available is None or available(provider)):
                return cand, idx, pos, total
        cand = self.model_for_subscription(provider)
        return cand, None, pos, total

    def pick_candidate(self, tier: str,
                       available: Callable[[str], bool] | None = None,
                       start: int = 0) -> tuple[Tier, int] | tuple[None, None]:
        """First available pool entry at/after `start` (preferred wallet first
        via effective_pool). Returns (None, None) when the tier has nothing."""
        pool = self.effective_pool(tier)
        for index in range(start, len(pool)):
            if available is None or available(pool[index].provider):
                return pool[index], index
        return None, None

    def ladder_from(self, tier: str, candidate_index: int = 0,
                    available: Callable[[str], bool] | None = None,
                    ) -> list[tuple[str, Tier, int]]:
        """Attempt plan: remaining candidates in this tier's pool first (same
        quality, next wallet), then each higher rung's available candidates.
        Never steps down — a routed tier is a quality floor, not a ceiling."""
        plan: list[tuple[str, Tier, int]] = []
        rung = TIERS.index(tier)
        for name in TIERS[rung:]:
            pool = self.effective_pool(name)
            start = candidate_index if name == tier else 0
            for index in range(start, len(pool)):
                if available is None or available(pool[index].provider):
                    plan.append((name, pool[index], index))
        return plan

    def route(self, messages: list[dict], model: str,
              header_mode: str | None = None,
              session: str | None = None,
              available: Callable[[str], bool] | None = None,
              ) -> tuple[Route, Classification]:
        mode = self.resolve_mode(model, header_mode)
        pinned = self.tier_for_mode(mode)
        if pinned is not None:
            verdict = Classification(self.pinned_verdict(mode), 0, "manual")
            return self._to_route(pinned, 0, mode, verdict, available)
        # Orchestrator sees only the latest user turn (not the system prompt).
        verdict = self.classifier.classify(latest_user_text(messages))
        tier = VERDICT_TO_TIER.get(verdict.verdict, "everyday")
        if mode == "weak-first-escalate":
            if self.tracker.observe_request(session, messages):
                rung = min(TIERS.index(tier) + 1, len(TIERS) - 1)
                tier = TIERS[rung]
                return self._to_route(tier, 0, mode, verdict, available, escalated=True)
        return self._to_route(tier, 0, mode, verdict, available)

    def _to_route(self, tier: str, start: int, mode: str, verdict: Classification,
                  available: Callable[[str], bool] | None,
                  escalated: bool = False) -> tuple[Route, Classification]:
        from .errors import NoSubscriptionAuth

        candidate, index = self.pick_candidate(tier, available, start)
        if candidate is None:
            # Step down the ladder first: a tier with no ready wallet degrades
            # to the nearest lower rung that can serve.
            rung = TIERS.index(tier)
            for name in reversed(TIERS[:rung]):
                candidate, index = self.pick_candidate(name, available)
                if candidate is not None:
                    tier = name
                    break
            else:
                # Nothing below (e.g. everyday is empty/cooling): step up to
                # the nearest higher servable rung rather than failing closed.
                for name in TIERS[rung + 1:]:
                    candidate, index = self.pick_candidate(name, available)
                    if candidate is not None:
                        tier = name
                        break
                else:
                    raise NoSubscriptionAuth(
                        "no tier has a logged-in, transport-ready candidate; "
                        "run `monti login <provider>` for at least one provider "
                        "in the configured pools")
        return Route(tier, candidate, index, mode, verdict.verdict,
                     escalated=escalated), verdict
