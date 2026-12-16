"""Unit tests for TUI helpers (no Textual driver required)."""

from model_router.tui.app import should_use_tui
from model_router.tui.blocks import (
    classify_prompt,
    format_duration,
    format_model,
    format_quota_lines,
    format_rate_window,
    format_task_rail,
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


def test_format_task_rail_shows_open_items():
    assert format_task_rail([]) == "none"
    text = format_task_rail([
        {"id": "a", "content": "Add git show", "status": "in_progress"},
        {"id": "b", "content": "Write tests", "status": "pending"},
        {"id": "c", "content": "Done already", "status": "completed"},
    ])
    assert text.splitlines() == ["[>] Add git show", "[ ] Write tests", "1 done"]


def test_format_helpers():
    assert format_wallet("zai") == "● Z.ai"
    block = format_wallet(
        "kimi", position=2, total=3, hint=True,
        all_providers=["zai", "kimi", "anthropic"])
    assert block.splitlines() == ["○ Z.ai", "● Kimi", "○ Anthropic"]
    assert format_model("glm-5.3-flash") == "GLM 5.3 Flash"
    assert short_model("claude-haiku-4-5") == "Haiku 4.5"
    assert short_model("kimi-for-coding-highspeed") == "Kimi Fast"


def test_format_duration_and_rate_window():
    assert format_duration(45) == "45s"
    assert format_duration(12 * 60) == "12m"
    assert format_duration(2 * 3600 + 41 * 60) == "2h41m"
    assert format_duration(3 * 86400 + 2 * 3600) == "3d2h"
    now = 1_700_000_000.0
    line = format_rate_window(
        {"label": "5h", "percent_used": 38.4, "remaining": None, "limit": None,
         "reset_at": now + 2 * 3600 + 41 * 60, "reset_after_s": None}, now)
    assert line == "5h: 38% used · resets in 2h41m"
    line = format_rate_window(
        {"label": "tokens", "percent_used": None, "remaining": 750, "limit": 1000,
         "reset_at": None, "reset_after_s": 300}, now)
    assert line == "tokens: 750/1,000 left · resets in 5m"


def test_format_quota_lines():
    now = 1_700_000_000.0
    text = format_quota_lines(
        ["anthropic", "kimi", "zai"], "anthropic",
        usage={"anthropic": (84000, 12), "kimi": (12000, 3)},
        snapshots={"anthropic": {"windows": [
            {"label": "5h", "percent_used": 38.0, "remaining": None, "limit": None,
             "reset_at": now + 7200, "reset_after_s": None},
            {"label": "7d", "percent_used": 12.0, "remaining": None, "limit": None,
             "reset_at": None, "reset_after_s": 3 * 86400},
        ]}},
        now_ts=now)
    lines = text.splitlines()
    assert lines[0] == "● Anthropic"
    assert lines[1] == "  5h: 38% used · resets in 2h"
    assert lines[2] == "  7d: 12% used · resets in 3d0h"
    assert lines[3] == "  local: 84k tok · 12 req"
    assert "○ Kimi 12k tok" in lines[4]
    assert "○ Z.ai" in lines[4]

    empty = format_quota_lines(["kimi"], "kimi", {}, {}, now_ts=now)
    assert empty == "● Kimi\n  no quota reported yet"
    assert format_quota_lines([], None, {}, {}) == "—"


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
