"""Live subscription model catalogs with a disk TTL cache.

Only models from logged-in subscriptions are stored. Refresh is best-effort:
a failed probe keeps the last good cache.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from pathlib import Path

from .models import coding_families, family_id, is_coding_model
from .store import TokenStore

CATALOG_TTL_S = 6 * 60 * 60  # 6 hours
CATALOG_FILENAME = "catalogs.json"


def catalog_path(store: TokenStore | None = None) -> Path:
    root = (store.root if store is not None
            else Path.home() / ".config" / "model-router")
    return root / CATALOG_FILENAME


def _ensure_mode(path: Path) -> None:
    try:
        if stat.S_IMODE(os.stat(path).st_mode) != 0o600:
            os.chmod(path, 0o600)
    except OSError:
        pass


def load_cache(path: Path | None = None,
               store: TokenStore | None = None) -> dict:
    target = path or catalog_path(store)
    try:
        data = json.loads(target.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"fetched_at": 0, "providers": {}}
    if not isinstance(data, dict):
        return {"fetched_at": 0, "providers": {}}
    providers = data.get("providers") or {}
    if not isinstance(providers, dict):
        providers = {}
    cleaned = {
        str(pid): [str(m) for m in models]
        for pid, models in providers.items()
        if isinstance(models, list)
    }
    fetched = data.get("fetched_at") or 0
    try:
        fetched_at = float(fetched)
    except (TypeError, ValueError):
        fetched_at = 0.0
    return {"fetched_at": fetched_at, "providers": cleaned}


def save_cache(data: dict, path: Path | None = None,
               store: TokenStore | None = None) -> Path:
    target = path or catalog_path(store)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    payload = {
        "fetched_at": float(data.get("fetched_at") or time.time()),
        "providers": {
            str(pid): [str(m) for m in models]
            for pid, models in (data.get("providers") or {}).items()
            if isinstance(models, list)
        },
    }
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".catalogs-",
                               suffix=".tmp")
    closed = False
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            closed = True
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
    _ensure_mode(target)
    return target


def cache_age_s(data: dict | None = None, *,
                path: Path | None = None,
                store: TokenStore | None = None) -> float | None:
    """Seconds since last successful fetch, or None when never fetched."""
    blob = data if data is not None else load_cache(path, store)
    fetched = float(blob.get("fetched_at") or 0)
    if fetched <= 0:
        return None
    return max(0.0, time.time() - fetched)


def is_stale(data: dict | None = None, *,
             ttl_s: float = CATALOG_TTL_S,
             path: Path | None = None,
             store: TokenStore | None = None) -> bool:
    age = cache_age_s(data, path=path, store=store)
    if age is None:
        return True
    return age >= ttl_s


def refresh_catalogs(store: TokenStore, *,
                     force: bool = False,
                     ttl_s: float = CATALOG_TTL_S,
                     path: Path | None = None) -> dict:
    """Probe live catalogs when stale (or force). Keep last good on failure."""
    from .onboarding import probe_catalogs

    target = path or catalog_path(store)
    cached = load_cache(target, store)
    if not force and not is_stale(cached, ttl_s=ttl_s):
        return cached

    logged_in = set(store.providers())
    if not logged_in:
        return cached

    try:
        live = probe_catalogs(store, logged_in)
    except Exception:  # noqa: BLE001 — best-effort; keep cache
        return cached

    providers: dict[str, list[str]] = dict(cached.get("providers") or {})
    any_ok = False
    for provider, models in live.items():
        if models:
            providers[provider] = list(models)
            any_ok = True
        elif provider not in providers:
            providers[provider] = []

    if not any_ok and cached.get("providers"):
        return cached

    fresh = {"fetched_at": time.time(), "providers": providers}
    try:
        save_cache(fresh, target, store)
    except OSError:
        pass
    return fresh


def ensure_catalogs(store: TokenStore, *,
                    force: bool = False,
                    ttl_s: float = CATALOG_TTL_S,
                    path: Path | None = None) -> dict[str, list[str]]:
    """Return provider → model ids, refreshing when the TTL expired."""
    data = refresh_catalogs(store, force=force, ttl_s=ttl_s, path=path)
    return {
        pid: list(models)
        for pid, models in (data.get("providers") or {}).items()
        if isinstance(models, list)
    }


def provider_catalog(store: TokenStore, provider_id: str, *,
                     force: bool = False) -> list[str] | None:
    catalogs = ensure_catalogs(store, force=force)
    if provider_id not in catalogs:
        return None
    return catalogs[provider_id] or None


def all_coding_families(catalogs: dict[str, list[str] | None]
                        ) -> dict[str, list[str]]:
    """provider → unique coding families from catalogs."""
    out: dict[str, list[str]] = {}
    for provider, models in catalogs.items():
        families = coding_families(models or [])
        if families:
            out[provider] = families
    return out


def merge_families_into_tiers(
        tiers: dict[str, list[dict]],
        catalogs: dict[str, list[str] | None],
        *,
        known_placement: dict[str, str] | None = None,
        default_tier: str = "moderate",
) -> tuple[dict[str, list[dict]], list[str]]:
    """Append newly seen coding families into tier pools without reordering.

    `known_placement` maps `provider/family` → tier name. Unknown families
    land in `default_tier`. Returns (tiers, notes).
    """
    from .config import TIERS

    placement = known_placement or {}
    notes: list[str] = []
    # Deep-ish copy of list-of-dicts.
    result = {tier: [dict(e) for e in (tiers.get(tier) or [])] for tier in TIERS}
    existing = {
        (e["provider"], family_id(e["model"]).lower())
        for entries in result.values()
        for e in entries
    }

    for provider, models in sorted(catalogs.items()):
        for fam in coding_families(models or []):
            fam_l = fam.lower()
            key = (provider, fam_l)
            if key in existing:
                continue
            # Dated snapshots (e.g. claude-haiku-4-5-20251001) already covered
            # by an existing family prefix on the same provider.
            if any(p == provider and (fam_l.startswith(m + "-") or m.startswith(fam_l + "-"))
                   for p, m in existing):
                continue
            if not is_coding_model(fam):
                continue
            tier = placement.get(f"{provider}/{fam_l}") or default_tier
            if tier not in result:
                tier = default_tier
            result[tier].append({"provider": provider, "model": fam})
            existing.add(key)
            notes.append(f"added {provider}/{fam} → {tier}")
    return result, notes
