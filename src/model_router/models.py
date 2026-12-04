"""Model families vs effort levels.

Subscription catalogs often encode effort in the UID (`gpt-5-5-medium`).
Monti treats the product family and the effort level as separate controls:
pools and `/models` use families; `/effort` rewrites the outbound UID at
request time.
"""

from __future__ import annotations

# Effort levels (default medium).
EFFORT_LEVELS = ("low", "medium", "high", "max")
DEFAULT_EFFORT = "medium"

# Suffixes that are effort / thinking knobs, not distinct products.
# Order matters: longer / more specific first so `-xhigh` wins over `-high`.
_EFFORT_SUFFIXES = (
    "-thinking",
    "-minimal",
    "-medium",
    "-xhigh",
    "-high",
    "-low",
    "-max",
    "-fast",
)

# Map stripped suffix (without leading dash) → canonical effort level.
_SUFFIX_TO_EFFORT = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "max",
    "xhigh": "max",
    "thinking": "high",
    "minimal": "low",
    "fast": "low",
}

# SKU / plan variants that stay part of the family id (not effort).
# e.g. kimi-for-coding-highspeed, muse-spark-1.3-contributor

# Non-coding catalog noise — never pool or offer in /models.
_NON_CODING_PREFIXES = (
    "muse-image-",
    "muse-voice-",
    "muse-voice",
    "sam-",
    "assetgen-",
    "text-embedding-",
    "copilot-search-",
    "microsoft-decision-",
)

_NON_CODING_SUFFIXES = (
    "-decisions",
)


def normalize_effort(value: str | None) -> str:
    """Return a canonical effort level or raise ValueError."""
    raw = (value or DEFAULT_EFFORT).strip().lower()
    if raw in ("med", "mid"):
        raw = "medium"
    if raw not in EFFORT_LEVELS:
        raise ValueError(
            f"Unknown effort {value!r}. Expected one of: {', '.join(EFFORT_LEVELS)}")
    return raw


def strip_effort(model_id: str) -> tuple[str, str | None]:
    """Split `gpt-5-5-medium` → (`gpt-5-5`, `medium`).

    SKU suffixes like `-highspeed` / `-contributor` are kept on the family.
    """
    raw = (model_id or "").strip()
    if not raw:
        return "", None
    lowered = raw.lower()
    for suffix in _EFFORT_SUFFIXES:
        if lowered.endswith(suffix):
            family = raw[: -len(suffix)]
            if not family:
                return raw, None
            tag = suffix[1:]  # drop leading dash
            return family, _SUFFIX_TO_EFFORT.get(tag)
    return raw, None


def family_id(model_id: str) -> str:
    """Canonical family id for pooling and wallet-agnostic menus."""
    family, _effort = strip_effort(model_id)
    return family or (model_id or "").strip()


def is_coding_model(model_id: str) -> bool:
    """False for image/voice/embedding/segmentation catalog noise."""
    lowered = (model_id or "").strip().lower()
    if not lowered:
        return False
    if any(lowered.startswith(p) for p in _NON_CODING_PREFIXES):
        return False
    if any(lowered.endswith(s) for s in _NON_CODING_SUFFIXES):
        return False
    return True


def same_family(a: str, b: str) -> bool:
    return family_id(a).lower() == family_id(b).lower()


def resolve_model_uid(family: str, effort: str,
                      catalog: list[str] | None = None) -> str:
    """Pick the exact outbound UID for a family + effort.

    Preference order:
      1. `{family}-{effort}` when present in catalog
      2. `{family}-medium` when present
      3. bare `{family}` when present
      4. first catalog entry with the same family
      5. bare `{family}` (never invent an effort suffix absent from catalog)
    """
    fam = family_id(family) or (family or "").strip()
    if not fam:
        return ""
    level = normalize_effort(effort)
    preferred = f"{fam}-{level}"
    medium = f"{fam}-{DEFAULT_EFFORT}"

    if not catalog:
        # No listing endpoint or empty catalog (e.g. openai, xai): keep bare id.
        return fam

    exact = {entry: entry for entry in catalog}
    lowered = {entry.lower(): entry for entry in catalog}

    def pick(*candidates: str) -> str | None:
        for cand in candidates:
            if cand in exact:
                return exact[cand]
            hit = lowered.get(cand.lower())
            if hit is not None:
                return hit
        return None

    hit = pick(preferred, medium, fam)
    if hit is not None:
        return hit

    fam_lower = fam.lower()
    for entry in catalog:
        if family_id(entry).lower() == fam_lower:
            return entry
    return fam


def _anthropic_supports_effort(model_id: str) -> bool:
    """Anthropic Messages API `output_config.effort` support matrix.

    Supported on Claude 5.x (all families), Opus 4.5+, and Sonnet 4.6+.
    Explicitly rejected (400) on Claude Haiku 4.5 and older 4.x models.
    """
    m = (model_id or "").strip().lower()
    if not m.startswith("claude-"):
        return False
    if any(m.startswith(p) for p in (
        "claude-fable-5",
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-haiku-5",
        "claude-opus-4-5",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-sonnet-4-6",
    )):
        return True
    return False


def _openai_supports_effort(model_id: str) -> bool:
    """OpenAI Codex Responses API `reasoning.effort` support."""
    m = (model_id or "").strip().lower()
    return m.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4"))


def supports_effort(provider: str, model: str,
                    catalog: list[str] | None = None) -> bool:
    """True when provider+model honors Monti's effort setting (UID or API)."""
    pid = (provider or "").strip().lower()
    fam = (family_id(model) or model or "").strip()
    if not fam:
        return False
    # 1) Effort-suffixed UIDs in the provider's live catalog (e.g. Windsurf).
    if catalog:
        fam_l = fam.lower()
        for entry in catalog:
            efam, eff = strip_effort(entry)
            if eff is not None and efam.lower() == fam_l:
                return True
    # 2) Native JSON effort parameters on verified gateways.
    if pid == "anthropic":
        return _anthropic_supports_effort(fam)
    if pid == "openai":
        return _openai_supports_effort(fam)
    return False


def openai_reasoning_effort(effort: str | None) -> str:
    """Map Monti effort level to OpenAI Responses `reasoning.effort`."""
    level = normalize_effort(effort)
    return "xhigh" if level == "max" else level


def coding_families(catalog: list[str] | None) -> list[str]:
    """Unique coding family ids from a provider catalog (stable order)."""
    if not catalog:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for entry in catalog:
        if not is_coding_model(entry):
            continue
        fam = family_id(entry)
        key = fam.lower()
        if not fam or key in seen:
            continue
        seen.add(key)
        out.append(fam)
    return out
