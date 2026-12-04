"""Unit tests for TUI helpers (no Textual driver required)."""

from model_router.tui.app import should_use_tui
from model_router.tui.blocks import (
    classify_prompt,
    format_model,
    format_wallet,
    short_model,
    tool_preview,
)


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
