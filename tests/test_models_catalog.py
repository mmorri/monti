"""Model family / effort resolution and catalog cache."""

from __future__ import annotations

import io
import time
from pathlib import Path
from types import SimpleNamespace

from model_router.agent import TerminalAgent
from model_router.catalog import (
    CATALOG_TTL_S,
    ensure_catalogs,
    is_stale,
    load_cache,
    save_cache,
)
from model_router.classifier import Classifier
from model_router.config import RouterConfig, Tier
from model_router.models import (
    DEFAULT_EFFORT,
    family_id,
    is_coding_model,
    resolve_model_uid,
    strip_effort,
)
from model_router.permissions import PermissionConfig, PermissionEngine
from model_router.router import Router
from model_router.store import TokenStore


def test_strip_effort_and_family():
    assert strip_effort("gpt-5-5-medium") == ("gpt-5-5", "medium")
    assert strip_effort("gpt-5-5-high") == ("gpt-5-5", "high")
    assert strip_effort("claude-fable-5-1-max") == ("claude-fable-5-1", "max")
    assert strip_effort("claude-haiku-4-5") == ("claude-haiku-4-5", None)
    # SKU suffixes stay on the family.
    assert strip_effort("kimi-for-coding-highspeed") == (
        "kimi-for-coding-highspeed", None)
    assert strip_effort("muse-spark-1.3-contributor") == (
        "muse-spark-1.3-contributor", None)
    assert family_id("gpt-5-5-low") == "gpt-5-5"


def test_resolve_model_uid_windsurf_and_bare():
    catalog = [
        "gpt-5-5-low", "gpt-5-5-medium", "gpt-5-5-high", "gpt-5-5-max",
        "claude-haiku-4-5",
    ]
    assert resolve_model_uid("gpt-5-5", "high", catalog) == "gpt-5-5-high"
    assert resolve_model_uid("gpt-5-5", "medium", catalog) == "gpt-5-5-medium"
    # Missing effort level falls back to medium.
    assert resolve_model_uid("gpt-5-5", "low",
                             ["gpt-5-5-medium", "gpt-5-5-high"]) == "gpt-5-5-medium"
    # Bare anthropic id with no effort variants.
    assert resolve_model_uid("claude-haiku-4-5", "high",
                             ["claude-haiku-4-5"]) == "claude-haiku-4-5"
    # Dated snapshot only (no bare or effort suffix): must NOT invent -high.
    assert resolve_model_uid("claude-haiku-4-5", "high",
                             ["claude-haiku-4-5-20251001"]) == "claude-haiku-4-5"
    # No catalog (None or []) → bare family, never an invented suffix.
    assert resolve_model_uid("gpt-6-sol", "max", None) == "gpt-6-sol"
    assert resolve_model_uid("gpt-6-sol", "max", []) == "gpt-6-sol"
    assert DEFAULT_EFFORT == "medium"


def test_non_coding_filtered():
    assert not is_coding_model("muse-image-1.0")
    assert not is_coding_model("muse-voice-transcribe-1.0")
    assert not is_coding_model("sam-3.1")
    assert is_coding_model("muse-spark-1.3")


def test_catalog_cache_ttl(tmp_path: Path):
    store = TokenStore(tmp_path)
    path = tmp_path / "catalogs.json"
    save_cache({"fetched_at": time.time(),
                "providers": {"kimi": ["k3", "kimi-for-coding"]}}, path, store)
    cached = load_cache(path, store)
    assert cached["providers"]["kimi"] == ["k3", "kimi-for-coding"]
    assert not is_stale(cached, ttl_s=CATALOG_TTL_S)
    cached["fetched_at"] = time.time() - CATALOG_TTL_S - 10
    assert is_stale(cached, ttl_s=CATALOG_TTL_S)
    # ensure with empty store (no logins) keeps cache without probing.
    assert ensure_catalogs(store, path=path)["kimi"] == ["k3", "kimi-for-coding"]


class _FakeGateway:
    def __init__(self, tiers: dict):
        self._tiers = tiers

    def tier_status(self):
        out = {}
        for name, cands in self._tiers.items():
            rows = [{"provider": c.provider, "model": c.model,
                     "ok": True, "transport": "ok"} for c in cands]
            out[name] = {"ok": True, "candidates": rows}
        return out

    def cooling(self, provider_id: str) -> bool:
        return False


def _agent(tmp_path, tiers=None, catalogs=None):
    cfg = RouterConfig()
    cfg.tiers = tiers or {
        "everyday": [Tier("zai", "glm-5.3-flash")],
        "moderate": [Tier("windsurf", "gpt-5-5")],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    store = TokenStore(tmp_path)
    cat = catalogs if catalogs is not None else {
        "windsurf": ["gpt-5-5-low", "gpt-5-5-medium", "gpt-5-5-high",
                     "gpt-5-5-max", "claude-fable-5-1-medium", "swe-1-7"],
        "zai": ["glm-5.3-flash", "glm-5.3"],
    }
    app = SimpleNamespace(
        config=cfg,
        gateway=_FakeGateway(cfg.tiers),
        router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _r: None)),
        requests=SimpleNamespace(append=lambda *_a, **_k: None),
        available=lambda _p: True,
        store=store,
        catalogs=cat,
        effort=DEFAULT_EFFORT,
    )

    def _resolve(provider, model, effort=None):
        return resolve_model_uid(
            family_id(model) or model, effort or app.effort,
            app.catalogs.get(provider))

    app.resolve_outbound_model = _resolve
    return TerminalAgent(
        app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
        yes=True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=tmp_path,
            sandbox_available=False),
    )


def test_models_menu_includes_catalog_families(tmp_path):
    agent = _agent(tmp_path)
    menu = agent.select_model("")
    assert "GPT 5.5" in menu
    assert "Fable 5.1" in menu  # catalog-only on windsurf
    assert "Swe 1.7" in menu or "SWE 1.7" in menu


def test_catalog_only_model_session_pins(tmp_path):
    agent = _agent(tmp_path)
    note = agent.select_model("Fable 5.1")
    assert "Fable 5.1" in note
    pin = agent.app.router._session_pin
    assert pin is not None
    assert pin.provider == "windsurf"
    assert family_id(pin.model) == "claude-fable-5-1"
    # /mode clears the pin.
    agent.select_mode("auto")
    assert agent.app.router._session_pin is None


def test_effort_default_and_changes_resolved_uid(tmp_path):
    agent = _agent(tmp_path)
    assert agent.effort == "medium"
    listed = agent.select_effort("")
    assert "›medium" in listed
    assert "effort high" in agent.select_effort("high")
    assert agent.effort == "high"
    # Preferred model key unchanged when only effort moves.
    agent.select_model("GPT 5.5")
    key = agent.app.router._preferred_model_key
    agent.select_effort("max")
    assert agent.app.router._preferred_model_key == key
    uid = agent.app.resolve_outbound_model("windsurf", "gpt-5-5",
                                          effort=agent.effort)
    assert uid == "gpt-5-5-max"


def test_supports_effort_and_wire_payloads():
    from model_router.models import supports_effort
    from model_router.providers.anthropic import to_messages_payload
    from model_router.providers.base import ChatRequest
    from model_router.providers.responses import to_responses_payload

    # Anthropic: 5.x / Opus 4.5+ / Sonnet 4.6+ support effort; Haiku 4.5 does not.
    assert supports_effort("anthropic", "claude-sonnet-5-5") is True
    assert supports_effort("anthropic", "claude-fable-5-2") is True
    assert supports_effort("anthropic", "claude-haiku-5-5") is True
    assert supports_effort("anthropic", "claude-opus-4-7") is True
    assert supports_effort("anthropic", "claude-haiku-4-5") is False

    # OpenAI Codex: GPT-5/6/o-series support reasoning.effort.
    assert supports_effort("openai", "gpt-6-sol") is True
    assert supports_effort("openai", "gpt-6-astra") is True

    # Windsurf: depends on catalog having effort-suffixed UIDs for that family.
    ws_cat = ["swe-2-flash-medium", "swe-1-6-slow"]
    assert supports_effort("windsurf", "swe-2-flash", ws_cat) is True
    assert supports_effort("windsurf", "swe-1-6-slow", ws_cat) is False

    # Other providers without effort support.
    assert supports_effort("zai", "glm-5.3-flash", ["glm-5.3-flash"]) is False
    assert supports_effort("kimi", "k3", ["k3"]) is False
    assert supports_effort("copilot", "gpt-6-sol", ["gpt-6-sol"]) is False

    # Wire payloads: OpenAI Responses maps max -> xhigh.
    oai = to_responses_payload(ChatRequest(
        messages=[{"role": "user", "content": "hi"}],
        model="gpt-6-sol", effort="max",
    ))
    assert oai["reasoning"] == {"effort": "xhigh"}

    # Wire payloads: Anthropic adds output_config.effort only on supported models.
    ant_ok = to_messages_payload(ChatRequest(
        messages=[{"role": "user", "content": "hi"}],
        model="claude-sonnet-5-5", effort="high",
    ))
    assert ant_ok["output_config"] == {"effort": "high"}

    ant_no = to_messages_payload(ChatRequest(
        messages=[{"role": "user", "content": "hi"}],
        model="claude-haiku-4-5", effort="high",
    ))
    assert "output_config" not in ant_no


def test_tui_rail_effort_dims_when_unsupported(tmp_path):
    import asyncio
    from textual.widgets import Static
    from model_router.tui.app import MontiApp

    agent = _agent(tmp_path)

    async def _run():
        tui = MontiApp(agent, agent.app)
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            effort_w = tui.query_one("#rail-effort", Static)
            # Initial head wallet is zai/glm-5.3-flash -> n/a & muted.
            assert "n/a" in str(effort_w.render())
            assert effort_w.has_class("rail-muted")

            # Selecting OpenAI GPT 6 Sol -> effort active, not muted.
            tui._handle_slash("/models GPT 6 Sol")
            await pilot.pause()
            assert str(effort_w.render()) == "medium"
            assert not effort_w.has_class("rail-muted")

            # Changing effort updates rail cleanly.
            tui._handle_slash("/effort max")
            await pilot.pause()
            assert str(effort_w.render()) == "max"
            assert not effort_w.has_class("rail-muted")

            # Switching back to Z.ai GLM 5.3 Flash keeps "max" visible as "(n/a)".
            tui._handle_slash("/models GLM 5.3 Flash")
            await pilot.pause()
            assert str(effort_w.render()) == "max (n/a)"
            assert effort_w.has_class("rail-muted")

    asyncio.run(_run())

