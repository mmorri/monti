"""Slash selectors for model / mode / wallet."""

from __future__ import annotations

import io
from types import SimpleNamespace

from model_router.agent import TerminalAgent
from model_router.classifier import Classifier
from model_router.config import RouterConfig, Tier
from model_router.permissions import PermissionConfig, PermissionEngine
from model_router.router import Router


class _FakeGateway:
    def __init__(self, tiers: dict):
        self._tiers = tiers
        self._cooldowns: dict[str, float] = {}

    def tier_status(self):
        out = {}
        for name, cands in self._tiers.items():
            rows = []
            for c in cands:
                cooling = self.cooling(c.provider)
                rows.append({
                    "provider": c.provider, "model": c.model,
                    "ok": not cooling, "transport": "cooling-down" if cooling else "ok",
                })
            out[name] = {"ok": any(r["ok"] for r in rows), "candidates": rows}
        return out

    def cooling(self, provider_id: str) -> bool:
        return False


def _agent(tmp_path, tiers=None):
    cfg = RouterConfig()
    cfg.tiers = tiers or {
        "everyday": [
            Tier("zai", "glm-5.3-flash"),
            Tier("kimi", "kimi-for-coding-highspeed"),
        ],
        "moderate": [
            Tier("anthropic", "claude-haiku-4-5"),
            Tier("windsurf", "claude-haiku-4-5"),  # same model, two wallets
        ],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    app = SimpleNamespace(
        config=cfg,
        gateway=_FakeGateway(cfg.tiers),
        router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _r: None)),
        requests=SimpleNamespace(append=lambda *_a, **_k: None),
        available=lambda _p: True,
        store=SimpleNamespace(),
        catalogs={},
        effort="medium",
    )
    return TerminalAgent(
        app, tmp_path, output=io.StringIO(), diagnostic=io.StringIO(),
        yes=True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=tmp_path,
            sandbox_available=False),
    )


def test_models_menu_is_wallet_agnostic(tmp_path):
    agent = _agent(tmp_path)
    menu = agent.select_model("")
    assert "Haiku 4.5" in menu
    assert "anthropic/claude-haiku-4-5" not in menu
    assert "anthropic, windsurf" in menu or "windsurf, anthropic" in menu
    mode_before = agent.mode
    note = agent.select_model("Haiku 4.5")
    assert "Haiku 4.5" in note and "wallet" in note
    assert agent.mode == mode_before  # model choice does not pin mode
    assert agent.app.router._preferred_model_key == "haiku 4.5"
    assert agent.app.router._preferred_provider in {"anthropic", "windsurf"}


def test_model_picks_less_used_wallet(tmp_path):
    agent = _agent(tmp_path)
    agent._wallet_tokens["anthropic"] = 50_000
    agent._wallet_tokens["windsurf"] = 100
    agent.select_model("Haiku 4.5")
    assert agent.app.router._preferred_provider == "windsurf"


def test_model_by_index_and_wallet_commands(tmp_path):
    agent = _agent(tmp_path)
    choices = agent.ready_model_options()
    assert choices
    note = agent.select_model("1")
    assert "model" in note
    listed = agent.select_wallet("")
    assert "zai" in listed and "kimi" in listed
    assert "wallet kimi" in agent.select_wallet("kimi")
    assert agent.app.router._preferred_provider == "kimi"


def test_effort_slash_default_medium(tmp_path):
    agent = _agent(tmp_path)
    assert agent.effort == "medium"
    assert "›medium" in agent.select_effort("")
    assert agent.select_effort("low") == "effort low"
    assert agent.effort == "low"


def test_tui_arrow_pickers_models_effort_wallet(tmp_path):
    import asyncio
    from model_router.tui.app import MontiApp, SelectScreen

    agent = _agent(tmp_path)

    async def _run():
        tui = MontiApp(agent, agent.app)
        async with tui.run_test(size=(120, 40)) as pilot:
            # 1) /effort opens SelectScreen; Down moves medium -> high, Enter applies.
            tui._handle_slash("/effort")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            await pilot.press("down", "enter")
            await pilot.pause()
            assert agent.effort == "high"
            assert not isinstance(tui.screen, SelectScreen)

            # 2) /wallet opens SelectScreen; Down moves zai -> kimi, Enter applies.
            tui._handle_slash("/wallet")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            await pilot.press("down", "enter")
            await pilot.pause()
            assert agent.app.router._preferred_provider == "kimi"

            # 3) /models opens searchable SelectScreen; arrows move & Enter selects.
            tui._handle_slash("/models")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            await pilot.press("down", "enter")
            await pilot.pause()
            assert agent.app.router._preferred_model_key == "kimi fast"

            # 4) /models filter + Enter selects matching model.
            tui._handle_slash("/models")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            for ch in "haiku":
                await pilot.press(ch)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert agent.app.router._preferred_model_key == "haiku 4.5"

            # 5) Esc cancels without changing effort.
            tui._handle_slash("/effort")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            await pilot.press("down", "escape")
            await pilot.pause()
            assert agent.effort == "high"
            assert not isinstance(tui.screen, SelectScreen)

    asyncio.run(_run())


def test_slash_autocomplete_matcher_and_tui(tmp_path):
    import asyncio
    from textual.widgets import OptionList
    from model_router.tui.app import MontiApp, SelectScreen
    from model_router.tui.blocks import match_slash_commands
    from model_router.tui.widgets import Composer

    # Pure matcher checks.
    assert [c for c, _ in match_slash_commands("/m")] == ["/models", "/mode", "/mcp"]
    assert match_slash_commands("/ef")[0][0] == "/effort"
    assert match_slash_commands("/models haiku") == []
    assert match_slash_commands("hello") == []

    agent = _agent(tmp_path)

    async def _run():
        tui = MontiApp(agent, agent.app)
        async with tui.run_test(size=(120, 40)) as pilot:
            menu = tui.query_one("#slash-menu", OptionList)
            composer = tui.query_one(Composer)
            assert not menu.display

            # Typing "/m" shows /models, /mode, /mcp; Down + Tab completes "/mode".
            for ch in "/m":
                await pilot.press(ch)
            await pilot.pause()
            assert menu.display
            assert [c for c, _ in tui._slash_matches] == ["/models", "/mode", "/mcp"]

            await pilot.press("down", "tab")
            await pilot.pause()
            assert composer.value == "/mode"
            assert not menu.display

            # Clearing and typing "/ef" + Enter launches /effort SelectScreen.
            composer.value = ""
            await pilot.pause()
            for ch in "/ef":
                await pilot.press(ch)
            await pilot.pause()
            assert menu.display
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(tui.screen, SelectScreen)
            await pilot.press("escape")
            await pilot.pause()

            # Typing "/al" + Tab completes "/allow " with trailing space.
            for ch in "/al":
                await pilot.press(ch)
            await pilot.pause()
            assert menu.display
            await pilot.press("tab")
            await pilot.pause()
            assert composer.value == "/allow "
            assert not menu.display

            # Typing "/" then Esc hides menu while keeping "/".
            composer.value = ""
            await pilot.pause()
            await pilot.press("/")
            await pilot.pause()
            assert menu.display
            await pilot.press("escape")
            await pilot.pause()
            assert not menu.display
            assert composer.value == "/"

    asyncio.run(_run())


def test_tui_cat_standing_thinking_sleeping(tmp_path):
    import asyncio
    import time
    from textual.widgets import Static
    from model_router.tui.app import MontiApp

    agent = _agent(tmp_path)

    async def _run():
        tui = MontiApp(agent, agent.app)
        tui._cat_sleep_after = 10.0
        async with tui.run_test(size=(120, 40)) as pilot:
            cat = tui.query_one("#rail-cat", Static)
            # Starts standing still as half-block pixel sprite.
            assert tui._cat_state == "standing"
            assert "▀" in str(cat.render())

            # Busy -> thinking animation advances colored pixel spans.
            tui._busy = True
            tui._tick_cat()
            await pilot.pause()
            assert tui._cat_state == "thinking"
            assert cat.has_class("cat-thinking")
            t0 = tui._cat_tick
            tui._tick_cat()
            await pilot.pause()
            assert tui._cat_tick >= t0 + 1

            # Turn finishes -> back to standing.
            tui._turn_done()
            await pilot.pause()
            assert tui._cat_state == "standing"
            assert not cat.has_class("cat-thinking")

            # Idle past threshold -> sleeping.
            tui._last_activity = time.monotonic() - 20.0
            tui._tick_cat()
            await pilot.pause()
            assert tui._cat_state == "sleeping"
            assert cat.has_class("cat-sleeping")

            # Typing wakes the cat up immediately to standing.
            await pilot.press("h")
            await pilot.pause()
            assert tui._cat_state == "standing"
            assert not cat.has_class("cat-sleeping")

    asyncio.run(_run())
