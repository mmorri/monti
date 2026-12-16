"""Textual widgets: Markdown transcript blocks, colored diffs, right rail, multiline composer."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.events import Key
from textual.message import Message
from textual.widgets import Label, Markdown, Static, TextArea

from .blocks import format_diff_rich, format_model, format_wallet, tool_preview
from .cat import CatState, cat_sprite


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


class AssistantBlock(Markdown):
    """Markdown-rendered assistant reply with syntax-highlighted code blocks."""

    def __init__(self, text: str = "", *, classes: str = "") -> None:
        super().__init__(text, classes=classes)
        self._text = text

    def set_text(self, text: str) -> None:
        self._text = text
        self.update(text)

    def append_text(self, chunk: str) -> None:
        self._text += chunk
        self.update(self._text)


class Transcript(VerticalScroll):
    """Main scrollback: color-coded chat / paste / Markdown assistant / diff tool blocks."""

    def add_user(self, text: str, *, pasted: bool = False) -> None:
        kind = "block-paste" if pasted else "block-user"
        prefix = "paste" if pasted else "you"
        self.mount(TranscriptBlock(f"{prefix}\n{text}", classes=f"block {kind}"))
        self.scroll_end(animate=False)

    def begin_assistant(self) -> AssistantBlock:
        block = AssistantBlock("", classes="block block-assistant")
        self.mount(block)
        self.scroll_end(animate=False)
        return block

    def append_assistant(self, block: AssistantBlock, text: str) -> None:
        block.append_text(text)
        self.scroll_end(animate=False)

    def add_tool(self, name: str, result: str | None = None) -> None:
        if result is not None and ("\n@@ " in result or "\n--- a/" in result):
            body = f"▸ {name}\n{tool_preview(result, limit=1800)}"
            self.mount(Static(format_diff_rich(body), classes="block block-tool"))
        else:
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
    """Right column: mascot cat, mode, wallet, model, effort, context, tools."""

    def compose(self) -> ComposeResult:
        yield Label("Monti", id="rail-title")
        yield Static(cat_sprite("standing", 0), id="rail-cat")
        yield Label("mode", classes="rail-label")
        yield Static("auto", id="rail-mode", classes="rail-body")
        yield Label("wallet", classes="rail-label")
        yield Static("—", id="rail-wallet", classes="rail-body")
        yield Label("quota", classes="rail-label")
        yield Static("—", id="rail-quota", classes="rail-body")
        yield Label("model", classes="rail-label")
        yield Static("—", id="rail-model", classes="rail-body")
        yield Label("effort", classes="rail-label")
        yield Static("medium", id="rail-effort", classes="rail-body")
        yield Label("context", classes="rail-label")
        yield Static("0 / 200k (0%)", id="rail-context", classes="rail-body")
        yield Label("tasks", classes="rail-label")
        yield Static("none", id="rail-tasks", classes="rail-body")
        yield Label("tools", classes="rail-label")
        yield Static("none yet", id="rail-tools", classes="rail-body")

    def set_cat(self, state: CatState, tick: int = 0) -> None:
        widget = self.query_one("#rail-cat", Static)
        widget.remove_class("cat-thinking", "cat-sleeping")
        if state == "thinking":
            widget.add_class("cat-thinking")
        elif state == "sleeping":
            widget.add_class("cat-sleeping")
        widget.update(cat_sprite(state, tick))

    def set_mode(self, mode: str, *, plan_mode: bool = False) -> None:
        widget = self.query_one("#rail-mode", Static)
        if plan_mode:
            widget.add_class("rail-plan")
            widget.update(f"{mode} · PLAN")
        else:
            widget.remove_class("rail-plan")
            widget.update(mode)

    def set_quota(self, text: str) -> None:
        self.query_one("#rail-quota", Static).update(text or "—")

    def set_context(self, label: str) -> None:
        self.query_one("#rail-context", Static).update(label or "0 / 200k (0%)")

    def set_tasks(self, text: str) -> None:
        self.query_one("#rail-tasks", Static).update(text or "none")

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


class Composer(TextArea):
    """Multiline prompt: Enter submits, Shift+Enter/Ctrl+J adds newline, Up/Down history."""

    class Submitted(Message):
        def __init__(self, composer: "Composer", value: str) -> None:
            super().__init__()
            self.composer = composer
            self.value = value

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("show_line_numbers", False)
        kwargs.setdefault("soft_wrap", True)
        kwargs.setdefault("placeholder", "Message Monti…  (/help · @file · Shift+Enter newline · Shift+Tab plan)")
        super().__init__(**kwargs)
        self.pending_paste = False
        self._history: list[str] = []
        self._history_index: int | None = None
        self._draft: str = ""

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        self.load_text(text or "")
        lines = self.text.splitlines()
        if lines:
            self.move_cursor((len(lines) - 1, len(lines[-1])))
        else:
            self.move_cursor((0, 0))

    @property
    def cursor_position(self) -> int:
        row, col = self.cursor_location
        lines = self.text.splitlines()
        return sum(len(lines[i]) + 1 for i in range(min(row, len(lines)))) + col

    @cursor_position.setter
    def cursor_position(self, pos: int) -> None:
        text = self.text
        target = max(0, min(pos, len(text)))
        before = text[:target]
        row = before.count("\n")
        col = len(before.rsplit("\n", 1)[-1])
        self.move_cursor((row, col))

    def push_history(self, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned and (not self._history or self._history[-1] != cleaned):
            self._history.append(cleaned)
            if len(self._history) > 200:
                self._history.pop(0)
        self._history_index = None
        self._draft = ""

    def history_prev(self) -> bool:
        if not self._history:
            return False
        if self._history_index is None:
            self._draft = self.text
            self._history_index = len(self._history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return True
        self.value = self._history[self._history_index]
        return True

    def history_next(self) -> bool:
        if self._history_index is None:
            return False
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            self.value = self._history[self._history_index]
        else:
            self._history_index = None
            self.value = self._draft
        return True

    def on_paste(self, event) -> None:  # noqa: ANN001 — Textual PasteEvent
        self.pending_paste = True

    async def _on_key(self, event: Key) -> None:
        # Let MontiApp's slash/@file popup claim arrows/Tab/Enter/Esc before TextArea bindings.
        app = self.app
        handler = getattr(app, "_handle_popup_key", None)
        if callable(handler) and handler(event):
            return
        if event.key == "shift+tab":
            event.stop()
            event.prevent_default()
            toggle = getattr(app, "action_toggle_plan", None)
            if callable(toggle):
                toggle()
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(Composer.Submitted(self, self.text))
            return
        if event.key == "up" and self.cursor_location[0] == 0:
            if self.history_prev():
                event.stop()
                event.prevent_default()
                return
        if event.key == "down":
            line_count = max(1, len(self.text.splitlines()))
            if self.cursor_location[0] >= line_count - 1 and self._history_index is not None:
                if self.history_next():
                    event.stop()
                    event.prevent_default()
                    return
        await super()._on_key(event)
