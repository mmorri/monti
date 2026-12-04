"""Textual widgets: transcript blocks + OpenCode-style right rail."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Label, Static

from .blocks import format_model, format_wallet, tool_preview


class TranscriptBlock(Static):
    """One colored scrollback block with mutable text."""

    def __init__(self, text: str = "", *, classes: str = "") -> None:
        super().__init__(text, classes=classes, markup=False)
        self._text = text

    def set_text(self, text: str) -> None:
        self._text = text
        self.update(text)

    def append_text(self, chunk: str) -> None:
        self._text += chunk
        self.update(self._text)


class Transcript(VerticalScroll):
    """Main scrollback: color-coded chat / paste / assistant / tool blocks."""

    def add_user(self, text: str, *, pasted: bool = False) -> None:
        kind = "block-paste" if pasted else "block-user"
        prefix = "paste" if pasted else "you"
        self.mount(TranscriptBlock(f"{prefix}\n{text}", classes=f"block {kind}"))
        self.scroll_end(animate=False)

    def begin_assistant(self) -> TranscriptBlock:
        block = TranscriptBlock("", classes="block block-assistant")
        self.mount(block)
        self.scroll_end(animate=False)
        return block

    def append_assistant(self, block: TranscriptBlock, text: str) -> None:
        block.append_text(text)
        self.scroll_end(animate=False)

    def add_tool(self, name: str, result: str | None = None) -> None:
        lines = [f"▸ {name}"]
        if result is not None:
            preview = tool_preview(result)
            if preview:
                lines.append(preview)
        self.mount(TranscriptBlock("\n".join(lines), classes="block block-tool"))
        self.scroll_end(animate=False)

    def add_system(self, text: str) -> None:
        self.mount(TranscriptBlock(text, classes="block block-system"))
        self.scroll_end(animate=False)

    def add_error(self, text: str) -> None:
        self.mount(TranscriptBlock(text, classes="block block-error"))
        self.scroll_end(animate=False)


class RightRail(Vertical):
    """Right column: mode, wallet, model, effort, tools."""

    def compose(self) -> ComposeResult:
        yield Label("Monti", id="rail-title")
        yield Label("mode", classes="rail-label")
        yield Static("auto", id="rail-mode", classes="rail-body")
        yield Label("wallet", classes="rail-label")
        yield Static("—", id="rail-wallet", classes="rail-body")
        yield Label("model", classes="rail-label")
        yield Static("—", id="rail-model", classes="rail-body")
        yield Label("effort", classes="rail-label")
        yield Static("medium", id="rail-effort", classes="rail-body")
        yield Label("tools", classes="rail-label")
        yield Static("none yet", id="rail-tools", classes="rail-body")

    def set_mode(self, mode: str) -> None:
        self.query_one("#rail-mode", Static).update(mode)

    def set_effort(self, effort: str, *, supported: bool = True) -> None:
        widget = self.query_one("#rail-effort", Static)
        level = effort or "medium"
        if supported:
            widget.remove_class("rail-muted")
            widget.update(level)
        else:
            widget.add_class("rail-muted")
            widget.update(f"{level} (n/a)")

    def set_route(self, tier: str, provider: str, model: str,
                  *, position: int | None = None, total: int | None = None,
                  hint: bool = False,
                  all_providers: list[str] | None = None) -> None:
        del tier  # routing tier is internal; rail shows subscription + model
        self.query_one("#rail-wallet", Static).update(
            format_wallet(provider, position=position, total=total, hint=hint,
                          all_providers=all_providers))
        self.query_one("#rail-model", Static).update(format_model(model))

    def set_tools(self, names: list[str]) -> None:
        shown = names[-8:] if names else []
        self.query_one("#rail-tools", Static).update(
            "\n".join(shown) if shown else "none yet")


class Composer(Input):
    """Bottom prompt; tracks whether the next submit came from a paste."""

    def __init__(self, **kwargs) -> None:
        super().__init__(placeholder="Message Monti…  (/help)", **kwargs)
        self.pending_paste = False

    def on_paste(self, event) -> None:  # noqa: ANN001 — Textual PasteEvent
        self.pending_paste = True
