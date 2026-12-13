"""Unit tests for TUI helpers (no Textual driver required)."""

from model_router.tui.app import should_use_tui
from model_router.tui.blocks import (
    classify_prompt,
    format_model,
    format_wallet,
    short_model,
    tool_preview,
)
from model_router.tui.cat import CAT_HEIGHT, CAT_WIDTH, cat_grid, cat_sprite


def test_classify_prompt_typed_vs_paste():
    assert classify_prompt("hello") == "user"
    assert classify_prompt("hello", pasted=True) == "paste"


def test_tool_preview_truncates():
    long = "x" * 1000
    preview = tool_preview(long, limit=50)
    assert len(preview) == 50
    assert preview.endswith("…")
    assert tool_preview("short") == "short"


def test_format_helpers():
    assert format_wallet("zai") == "● Z.ai"
    block = format_wallet(
        "kimi", position=2, total=3, hint=True,
        all_providers=["zai", "kimi", "anthropic"])
    assert block.splitlines() == ["○ Z.ai", "● Kimi", "○ Anthropic"]
    assert format_model("glm-5.3-flash") == "GLM 5.3 Flash"
    assert short_model("claude-haiku-4-5") == "Haiku 4.5"
    assert short_model("kimi-for-coding-highspeed") == "Kimi Fast"


def test_should_use_tui_gates(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert should_use_tui(plain=True, has_prompt=False) is False
    assert should_use_tui(plain=False, has_prompt=True) is False
    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_tui(plain=False, has_prompt=False) is False


def test_cat_frames_standing_thinking_sleeping():
    # Standing is still across ticks and renders as 22x6 half-block pixel art.
    assert cat_grid("standing", 0) == cat_grid("standing", 5)
    assert len(cat_grid("standing", 0)) == CAT_HEIGHT
    assert all(len(row) == CAT_WIDTH for row in cat_grid("standing", 0))
    sprite = cat_sprite("standing", 0)
    assert len(sprite.plain.splitlines()) == CAT_HEIGHT // 2
    assert all(ch == "▀" for line in sprite.plain.splitlines() for ch in line)

    # Thinking animates smoothly across distinct pixel grids.
    assert cat_grid("thinking", 0) != cat_grid("thinking", 3)
    assert cat_sprite("thinking", 0).spans != cat_sprite("thinking", 3).spans

    # Sleeping animates breathing + floating Z glyphs.
    assert cat_grid("sleeping", 0) != cat_grid("sleeping", 2)
    assert any("Z" in row or "z" in row for row in cat_grid("sleeping", 2))
