"""Diagnostics: audit config, token store permissions, catalogs, and live chat."""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from .config import TIERS, RouterConfig
from .errors import RouterError
from .gateway import Gateway
from .http import HttpStatusError, now_ms
from .onboarding import model_matches
from .providers.base import ChatRequest
from .store import TokenStore


def _probe_catalog(gateway: Gateway, store: TokenStore, provider_id: str) -> list[str] | None:
    creds = store.load(provider_id)
    if creds is None:
        return None
    try:
        models = gateway.provider_for(provider_id).list_models(creds)
    except Exception:  # noqa: BLE001 — catalog is best-effort
        return None
    return models or None


def _probe_chat(gateway: Gateway, provider_id: str, model: str) -> tuple[bool, str]:
    started = time.time()
    request = ChatRequest(
        messages=[{"role": "user", "content": "Reply with ok."}],
        model=model, stream=False, max_tokens=8, temperature=0,
    )
    try:
        transport, reopen = gateway.chat(provider_id, request)
        try:
            chunks = list(transport.run())
        except HttpStatusError as exc:
            if exc.status != 401:
                raise
            chunks = list(reopen().run())
    except (RouterError, HttpStatusError, OSError) as exc:
        return False, str(exc)
    elapsed_ms = int((time.time() - started) * 1000)
    reply = "".join(c.text for c in chunks if c.kind == "delta").strip()
    preview = reply[:24].replace("\n", " ") or "(empty)"
    return True, f"{elapsed_ms}ms · {preview!r}"


def run_doctor(config_path: Path | None, store: TokenStore, *,
               probe: bool = False, check_catalogs: bool = True,
               print_fn=print) -> int:
    """Audit local config, auth store, tier pools, and optionally live chat.

    Returns 0 when no errors were found, 1 otherwise.
    """
    errors = 0
    warnings = 0

    try:
        config = RouterConfig.load(config_path)
    except (ValueError, OSError) as exc:
        print_fn(f"[FAIL] config: {exc}")
        return 1

    source = str(config_path) if config_path else "built-in defaults"
    print_fn(f"[OK]   config: {source} (mode={config.default_mode}, "
             f"require_all_tiers={config.require_all_tiers}, port={config.port})")

    providers = store.providers()
    if not providers:
        print_fn("[FAIL] auth: no subscriptions stored (run `monti setup` or `monti login <provider>`)")
        errors += 1
    else:
        for provider_id in providers:
            path = store.path_for(provider_id)
            try:
                mode = stat.S_IMODE(os.stat(path).st_mode)
            except OSError as exc:
                print_fn(f"[FAIL] auth/{provider_id}: cannot stat {path}: {exc}")
                errors += 1
                continue
            if mode != 0o600:
                print_fn(f"[WARN] auth/{provider_id}: permissions {oct(mode)} (expected 0o600)")
                warnings += 1
            creds = store.load(provider_id)
            if creds is None:
                print_fn(f"[FAIL] auth/{provider_id}: unreadable or empty auth.json")
                errors += 1
                continue
            if creds.expires and creds.expires <= now_ms() and not creds.refresh:
                print_fn(f"[WARN] auth/{provider_id}: token expired and non-refreshable "
                         f"(run `monti login {provider_id}`)")
                warnings += 1
            else:
                who = f" ({creds.email or creds.account_id})" if (creds.email or creds.account_id) else ""
                print_fn(f"[OK]   auth/{provider_id}: logged in{who}")

    gateway = Gateway(config, store)
    status = gateway.tier_status()

    catalogs: dict[str, list[str] | None] = {}
    if check_catalogs:
        from .catalog import cache_age_s, ensure_catalogs

        cached = ensure_catalogs(store, force=True)
        age = cache_age_s(store=store)
        if age is None:
            print_fn("[WARN] catalogs: no cached fetch yet")
            warnings += 1
        else:
            print_fn(f"[OK]   catalogs: refreshed ({int(age)}s ago, "
                     f"{sum(len(v) for v in cached.values())} models)")
        for provider_id in providers:
            live = _probe_catalog(gateway, store, provider_id)
            fallback = cached.get(provider_id) or None
            catalogs[provider_id] = live if live is not None else fallback

    any_tier_ready = False
    probe_targets: list[tuple[str, str]] = []
    seen_probe: set[str] = set()
    for tier in TIERS:
        entry = status[tier]
        ready = [c for c in entry["candidates"] if c["ok"]]
        if ready:
            any_tier_ready = True
            summary = " · ".join(f"{c['provider']}/{c['model']}" for c in ready)
            print_fn(f"[OK]   tier/{tier}: {summary}")
            for candidate in ready:
                pid, model = candidate["provider"], candidate["model"]
                if pid not in seen_probe:
                    seen_probe.add(pid)
                    probe_targets.append((pid, model))
                catalog = catalogs.get(pid)
                if catalog is not None and not model_matches(model, catalog):
                    print_fn(f"[WARN] tier/{tier}: {pid}/{model} not found in live catalog")
                    warnings += 1
        else:
            reasons = "; ".join(
                f"{c['provider']}: {c['transport']}" for c in entry["candidates"]
            ) or "no candidates configured"
            if config.require_all_tiers:
                print_fn(f"[FAIL] tier/{tier}: disabled ({reasons})")
                errors += 1
            else:
                print_fn(f"[WARN] tier/{tier}: disabled ({reasons})")
                warnings += 1

    if not any_tier_ready and not config.require_all_tiers:
        print_fn("[FAIL] tiers: no tier has a usable candidate")
        errors += 1

    if config.classifier:
        clf_ready = [c for c in config.classifier if store.load(c.provider)]
        if clf_ready:
            summary = " -> ".join(f"{c.provider}/{c.model}" for c in clf_ready)
            print_fn(f"[OK]   classifier: {summary}")
            for candidate in clf_ready:
                catalog = catalogs.get(candidate.provider)
                if catalog is not None and not model_matches(candidate.model, catalog):
                    print_fn(f"[WARN] classifier: {candidate.provider}/{candidate.model} "
                             "not found in live catalog")
                    warnings += 1
        else:
            print_fn("[WARN] classifier: no configured classifier wallet logged in (heuristic fallback)")
            warnings += 1
    else:
        print_fn("[OK]   classifier: everyday-tier / heuristic fallback")

    if probe:
        if not probe_targets:
            print_fn("[WARN] probe: no ready providers to probe")
            warnings += 1
        for pid, model in probe_targets:
            ok, detail = _probe_chat(gateway, pid, model)
            if ok:
                print_fn(f"[OK]   probe/{pid}/{model}: {detail}")
            else:
                print_fn(f"[FAIL] probe/{pid}/{model}: {detail}")
                errors += 1

    print_fn(f"\nDoctor summary: {errors} error(s), {warnings} warning(s)")
    return 0 if errors == 0 else 1
