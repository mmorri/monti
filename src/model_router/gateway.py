"""Authenticated provider execution: refresh-before-expiry, 401 handling.

Per SPEC: on HTTP 401 refresh once, retry once, then fail with
RELOGIN_REQUIRED:<provider> — never silently degrade. Transient tier
failures (429/5xx/network) walk the ladder: remaining wallets in the same
tier first, then the next rung up. Quota-drained providers cool down for
policy.cooldown_seconds so rotation skips them.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path

from .config import TIERS, RouterConfig
from .errors import ReloginRequired
from .http import HttpStatusError
from .providers import create as create_provider
from .providers.base import ChatRequest, ChatTransport, Provider
from .store import Credentials, TokenStore

# Transient upstream failures worth retrying against the next wallet.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

# Error text that means "this wallet is spent for now" (not broken auth).
QUOTA_SIGNALS = ("quota", "rate limit", "rate_limit", "ratelimit",
                 "permission_denied", "insufficient", "overloaded",
                 "capacity", "too many requests")


def retryable_failure(exc: Exception) -> bool:
    if isinstance(exc, HttpStatusError):
        return exc.status in RETRYABLE_STATUSES
    return isinstance(exc, OSError)  # URLError / dropped connections


def quota_exhausted(exc: Exception) -> bool:
    """True when the provider refused on quota/rate grounds: cool it down."""
    if isinstance(exc, HttpStatusError) and exc.status == 429:
        return True
    return any(signal in str(exc).lower() for signal in QUOTA_SIGNALS)


def _header_float(headers: dict[str, str], name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _header_int(headers: dict[str, str], name: str) -> int | None:
    value = _header_float(headers, name)
    return int(value) if value is not None else None


def parse_rate_limit_headers(provider_id: str, headers, *,
                             now: float | None = None) -> dict | None:
    """Extract quota windows from provider response headers, when present.

    Recognized shapes (all optional, providers differ):
    - Anthropic unified: ``anthropic-ratelimit-unified-{5h,7d,…}-utilization``
      (0..1 fraction) + ``…-reset`` (epoch seconds).
    - Codex-style: ``x-codex-{primary,secondary}-used-percent`` +
      ``…-reset-after-seconds`` (+ optional ``…-window-minutes``).
    - Generic: ``x-ratelimit-{requests,tokens}-{limit,remaining,reset}``
      (reset read as epoch when implausibly large, else seconds-until).
    - ``retry-after`` (seconds or HTTP-date).

    Returns ``{"provider", "captured_at", "windows": [...]}`` or None when
    no recognized window is present. Providers that report nothing simply
    contribute no snapshot; local observed usage still applies.
    """
    if not headers:
        return None
    lowered = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    captured_at = time.time() if now is None else now
    windows: list[dict] = []

    def window(label: str, **fields) -> None:
        base = {"label": label, "percent_used": None, "remaining": None,
                "limit": None, "reset_at": None, "reset_after_s": None}
        base.update(fields)
        windows.append(base)

    unified_prefix = "anthropic-ratelimit-unified-"
    unified_names = sorted({
        key[len(unified_prefix):-len("-utilization")]
        for key in lowered
        if key.startswith(unified_prefix) and key.endswith("-utilization")
    })
    for name in unified_names:
        util = _header_float(lowered, f"{unified_prefix}{name}-utilization")
        percent = util * 100 if util is not None and util <= 1 else util
        window(name, percent_used=percent,
               reset_at=_header_float(lowered, f"{unified_prefix}{name}-reset"))

    for name in ("primary", "secondary"):
        percent = _header_float(lowered, f"x-codex-{name}-used-percent")
        if percent is None:
            continue
        minutes = lowered.get(f"x-codex-{name}-window-minutes", "")
        label = f"{name} ({minutes}m)" if minutes and minutes != "0" else name
        window(label, percent_used=percent,
               reset_after_s=_header_float(
                   lowered, f"x-codex-{name}-reset-after-seconds"))

    for dim in ("requests", "tokens"):
        found = False
        limit = remaining = None
        reset_at = reset_after = None
        for prefix in (f"x-ratelimit-{dim}-", f"x-rate-limit-{dim}-"):
            limit = _header_int(lowered, f"{prefix}limit")
            remaining = _header_int(lowered, f"{prefix}remaining")
            reset_raw = _header_float(lowered, f"{prefix}reset")
            if limit is None and remaining is None and reset_raw is None:
                continue
            found = True
            if reset_raw is not None:
                if reset_raw > 1e9:
                    reset_at = reset_raw
                else:
                    reset_after = reset_raw
            break
        if not found:
            continue
        percent = None
        if limit and remaining is not None:
            percent = max(0.0, min(100.0, (1 - remaining / limit) * 100))
        window(dim, percent_used=percent, remaining=remaining, limit=limit,
               reset_at=reset_at, reset_after_s=reset_after)

    retry_after = lowered.get("retry-after")
    if retry_after:
        seconds = _header_float(lowered, "retry-after")
        reset_at = None
        if seconds is None:
            try:
                from email.utils import parsedate_to_datetime

                parsed = parsedate_to_datetime(retry_after)
                if parsed is not None:
                    reset_at = parsed.timestamp()
            except (TypeError, ValueError):
                pass
        if seconds is not None or reset_at is not None:
            window("retry-after", reset_at=reset_at, reset_after_s=seconds)

    if not windows:
        return None
    return {"provider": provider_id, "captured_at": captured_at, "windows": windows}


class Gateway:
    def __init__(self, config: RouterConfig, store: TokenStore | None = None):
        self.config = config
        self.store = store or TokenStore()
        self._meta_lock = threading.Lock()
        self._providers: dict[str, Provider] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._cooldowns: dict[str, float] = {}  # provider -> epoch when back in rotation
        # Observed burn per wallet (tokens, requests), seeded from the request
        # log at startup and updated live. Routing prefers the least-burned
        # wallet in a tier so one subscription is not drained to its quota
        # window while identical wallets sit idle.
        self._usage_tokens: dict[str, int] = {}
        self._usage_requests: dict[str, int] = {}
        # Last provider-reported quota snapshot per wallet (rate-limit headers).
        self._rate_limits: dict[str, dict] = {}

    def _lock_for(self, provider_id: str) -> threading.Lock:
        with self._meta_lock:
            return self._locks.setdefault(provider_id, threading.Lock())

    def cooling(self, provider_id: str) -> bool:
        """True while a quota-drained provider stays out of rotation."""
        with self._meta_lock:
            return self._cooldowns.get(provider_id, 0) > time.time()

    def mark_cooldown(self, provider_id: str,
                      seconds: float | None = None) -> None:
        with self._meta_lock:
            self._cooldowns[provider_id] = (
                time.time() + (self.config.cooldown_seconds if seconds is None else seconds))

    def record_usage(self, provider_id: str, tokens: int | None) -> int:
        """Add one served request's burn to a wallet. Returns its token total.

        Providers that omit usage counts still register (as 1), so a wallet
        serving many un-metered calls does not look free forever.
        """
        amount = int(tokens) if tokens else 1
        with self._meta_lock:
            self._usage_tokens[provider_id] = self._usage_tokens.get(provider_id, 0) + amount
            self._usage_requests[provider_id] = self._usage_requests.get(provider_id, 0) + 1
            return self._usage_tokens[provider_id]

    def wallet_usage(self, provider_id: str) -> tuple[int, int]:
        """(tokens, requests) observed for a wallet in this process."""
        with self._meta_lock:
            return (self._usage_tokens.get(provider_id, 0),
                    self._usage_requests.get(provider_id, 0))

    def wallet_score(self, provider_id: str) -> float:
        """Routing score for a wallet: lower is better (least burned first)."""
        tokens, _requests = self.wallet_usage(provider_id)
        return float(tokens)

    def usage_snapshot(self) -> dict[str, int]:
        """provider -> observed tokens, for status surfaces."""
        with self._meta_lock:
            return dict(self._usage_tokens)

    def record_rate_limit_headers(self, provider_id: str, headers) -> dict | None:
        """Parse + store a wallet's latest provider-reported quota windows."""
        snapshot = parse_rate_limit_headers(provider_id, headers)
        if snapshot is None:
            return None
        with self._meta_lock:
            self._rate_limits[provider_id] = snapshot
        return snapshot

    def rate_limit_snapshot(self, provider_id: str) -> dict | None:
        with self._meta_lock:
            snapshot = self._rate_limits.get(provider_id)
        return dict(snapshot) if snapshot else None

    def rate_limit_snapshots(self) -> dict[str, dict]:
        with self._meta_lock:
            return {pid: dict(s) for pid, s in self._rate_limits.items()}

    def seed_usage_from_records(self, records) -> None:
        """Prime wallet scores from past request-log records (best-effort)."""
        for record in records:
            if not isinstance(record, dict) or not record.get("ok"):
                continue
            provider = record.get("provider")
            if not provider:
                continue
            usage = record.get("usage") or {}
            if not isinstance(usage, dict):
                usage = {}
            tokens = int(usage.get("total_tokens") or 0)
            if not tokens:
                tokens = (int(usage.get("prompt_tokens") or 0)
                          + int(usage.get("completion_tokens") or 0))
            self.record_usage(str(provider), tokens or None)

    def seed_usage_from_files(self, paths, *, max_records: int = 1000) -> None:
        """Seed from the tail of request-log files (oldest segment first)."""
        tail: deque[str] = deque(maxlen=max_records)
        for path in paths:
            try:
                lines = Path(path).read_text("utf-8", errors="replace").splitlines()
            except OSError:
                continue
            tail.extend(lines)
        records = []
        for line in tail:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
        self.seed_usage_from_records(records)

    def provider_for(self, provider_id: str) -> Provider:
        with self._meta_lock:
            if provider_id not in self._providers:
                options = dict(self.config.provider_options.get(provider_id, {}))
                self._providers[provider_id] = create_provider(provider_id, **options)
            return self._providers[provider_id]

    def credentials(self, provider_id: str) -> Credentials:
        # Serialized per provider: concurrent 401s must not double-refresh a
        # (possibly rotating) grant.
        with self._lock_for(provider_id):
            provider = self.provider_for(provider_id)
            creds = self.store.load(provider_id)
            if creds is None:
                raise ReloginRequired(provider_id)
            if provider.needs_refresh(creds):
                creds = provider.refresh(creds)
                self.store.save(provider_id, creds)
            return creds

    def chat(self, provider_id: str, request: ChatRequest):
        """Open a chat transport, refreshing first when expired.

        Returns (transport, refresher_for_401) where the refresher performs the
        single 401 refresh+reopen and raises ReloginRequired when dead.
        """
        creds = self.credentials(provider_id)
        provider = self.provider_for(provider_id)
        transport = self._attach_header_hook(
            provider_id, provider.open_chat(creds, request))

        def reopen_after_401() -> ChatTransport:
            with self._lock_for(provider_id):
                fresh = provider.refresh(self.store.load(provider_id) or creds)
                self.store.save(provider_id, fresh)
                return self._attach_header_hook(
                    provider_id, provider.open_chat(fresh, request))

        return transport, reopen_after_401

    def _attach_header_hook(self, provider_id: str, transport: ChatTransport) -> ChatTransport:
        """Route transport response headers into quota tracking (best-effort)."""
        try:
            transport.on_response_headers = (
                lambda headers: self.record_rate_limit_headers(provider_id, headers))
        except Exception:  # noqa: BLE001 — odd transport objects must not break chat
            pass
        return transport

    def tier_status(self) -> dict[str, dict]:
        """Startup probe: per-tier pools with per-candidate auth/transport state.

        A tier is ready when at least one pool entry is logged in and
        transport-capable. Cooling providers are reported but not ready.
        """
        from .errors import ProviderTransportUnavailable

        status: dict[str, dict] = {}
        for tier in TIERS:
            candidates = []
            for entry in self.config.tiers.get(tier, []):
                creds = self.store.load(entry.provider)
                used_tokens, used_requests = self.wallet_usage(entry.provider)
                candidate = {"provider": entry.provider, "model": entry.model,
                             "auth": bool(creds), "transport": "ok", "ok": False,
                             "used_tokens": used_tokens, "used_requests": used_requests,
                             "rate_limit": self.rate_limit_snapshot(entry.provider)}
                if not creds:
                    candidate["transport"] = "no-auth"
                elif self.cooling(entry.provider):
                    candidate["transport"] = "cooling-down"
                else:
                    try:
                        self.provider_for(entry.provider).open_chat(
                            creds, ChatRequest(messages=[], model=entry.model))
                    except ProviderTransportUnavailable as exc:
                        candidate["transport"] = f"unavailable: {exc}"
                    except Exception as exc:  # noqa: BLE001
                        candidate["transport"] = f"error: {exc}"
                    else:
                        candidate["ok"] = True
                candidates.append(candidate)
            status[tier] = {"ok": any(c["ok"] for c in candidates),
                            "candidates": candidates}
        return status
