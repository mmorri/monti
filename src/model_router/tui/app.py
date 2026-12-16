"""Textual Monti session: Grok-style blocks + OpenCode-style right rail."""

from __future__ import annotations

import threading
import time

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from ..agent import TerminalAgent, TurnCancelled
from ..config import TIERS
from ..errors import RouterError
from ..http import HttpStatusError
from ..proxy import ProxyApp
from .blocks import format_diff_rich, format_quota_lines, format_task_rail
from .cat import CAT_SLEEP_AFTER_S, CatState
from .theme import MONTI_CSS
from .widgets import AssistantBlock, Composer, RightRail, Transcript, TranscriptBlock


class ApproveScreen(ModalScreen[object]):
    """Agy-style permission prompt: once / session / deny (+ optional scope)."""

    CSS = """
    ApproveScreen {
        align: center middle;
    }
    #approve-box {
        width: 78;
        max-width: 94%;
        height: auto;
        max-height: 70%;
        background: #1e2228;
        border: solid #d46a6a;
        padding: 1 2;
    }
    #approve-actions {
        height: auto;
        align: right middle;
        margin-top: 1;
    }
    #approve-scope {
        margin-top: 1;
        border: solid #3d9e8c;
    }
    """

    def __init__(self, message: str, *, action: str = "", target: str = "",
                 widenable: bool = False) -> None:
        super().__init__()
        self.message = message
        self.perm_action = action
        self.target = target
        self.widenable = widenable and bool(target)

    def compose(self) -> ComposeResult:
        with Vertical(id="approve-box"):
            title = f"Allow {self.perm_action}?" if self.perm_action else "Allow this action?"
            yield Label(title)
            body = self.message[:2400]
            if "\n@@ " in body or "\n--- a/" in body:
                yield Static(format_diff_rich(body), id="approve-body")
            else:
                yield Static(body, id="approve-body", markup=False)
            if self.widenable:
                yield Label("Scope (edit to widen for this session)")
                yield Input(value=self.target, id="approve-scope")
            with Horizontal(id="approve-actions"):
                yield Button("Allow once", id="once", variant="success")
                yield Button("Allow session", id="session", variant="primary")
                yield Button("Deny", id="deny", variant="error")

    def _scope(self) -> str:
        if not self.widenable:
            return self.target
        try:
            return self.query_one("#approve-scope", Input).value.strip() or self.target
        except Exception:
            return self.target

    def on_button_pressed(self, event: Button.Pressed) -> None:
        kind = event.button.id or "deny"
        if kind == "deny":
            self.dismiss(("deny", None))
        else:
            self.dismiss((kind, self._scope()))


class AskUserScreen(ModalScreen[str]):
    """Modal prompt for the model's `ask_user` clarifying question tool."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    CSS = """
    AskUserScreen {
        align: center middle;
    }
    #ask-box {
        width: 72;
        max-width: 92%;
        height: auto;
        max-height: 80%;
        background: #1e2228;
        border: solid #5ec4b0;
        padding: 1 2;
    }
    #ask-title {
        color: #5ec4b0;
        text-style: bold;
        margin-bottom: 1;
    }
    #ask-options {
        height: auto;
        max-height: 12;
        background: #14171c;
        border: solid #2a3038;
        margin-bottom: 1;
    }
    #ask-input {
        border: solid #3d9e8c;
    }
    """

    def __init__(self, question: str, options: list[str] | None = None) -> None:
        super().__init__()
        self._question = question
        self._options = list(options or [])

    def compose(self) -> ComposeResult:
        with Vertical(id="ask-box"):
            yield Label(self._question, id="ask-title")
            if self._options:
                yield OptionList(
                    *(Option(opt, id=opt) for opt in self._options),
                    id="ask-options",
                )
            yield Input(placeholder="Or type a custom answer and press Enter…", id="ask-input")

    def on_mount(self) -> None:
        if self._options:
            self.query_one("#ask-options", OptionList).focus()
        else:
            self.query_one("#ask-input", Input).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(str(event.option.id or ""))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss("")


class SelectScreen(ModalScreen[str | None]):
    """Scrollable arrow-key selector modal for /models, /effort, /wallet, /mode."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    CSS = """
    SelectScreen {
        align: center middle;
    }
    #select-box {
        width: 72;
        max-width: 92%;
        height: auto;
        max-height: 82%;
        background: #1e2228;
        border: solid #3d9e8c;
        padding: 1 2;
    }
    #select-title {
        color: #5ec4b0;
        text-style: bold;
    }
    #select-sub {
        color: #7a8490;
        margin-bottom: 1;
    }
    #select-filter {
        margin-bottom: 1;
        border: solid #3d9e8c;
    }
    #select-list {
        height: auto;
        max-height: 22;
        background: #14171c;
        border: solid #2a3038;
    }
    #select-hint {
        color: #7a8490;
        margin-top: 1;
    }
    """

    def __init__(self, title: str, items: list[tuple[str, str]], *,
                 current: str | None = None, subtitle: str = "",
                 searchable: bool = False) -> None:
        super().__init__()
        self._title = title
        self._items = list(items)
        self._current = (current or "").lower()
        self._subtitle = subtitle
        self._searchable = searchable
        self._visible: list[tuple[str, str]] = list(items)

    def compose(self) -> ComposeResult:
        with Vertical(id="select-box"):
            yield Label(self._title, id="select-title")
            if self._subtitle:
                yield Label(self._subtitle, id="select-sub")
            if self._searchable:
                yield Input(placeholder="Filter… (↑/↓ scroll · Enter select · Esc cancel)",
                            id="select-filter")
            yield OptionList(id="select-list")
            yield Label("↑/↓ move · Enter select · Esc cancel", id="select-hint")

    def on_mount(self) -> None:
        self._populate(self._items)
        if self._searchable:
            self.query_one("#select-filter", Input).focus()
        else:
            self.query_one("#select-list", OptionList).focus()

    def _populate(self, items: list[tuple[str, str]]) -> None:
        self._visible = list(items)
        olist = self.query_one("#select-list", OptionList)
        olist.clear_options()
        highlight = 0
        for idx, (value, label) in enumerate(self._visible):
            mark = "› " if self._current and value.lower() == self._current else "  "
            olist.add_option(Option(f"{mark}{label}", id=value))
            if self._current and value.lower() == self._current:
                highlight = idx
        if self._visible:
            olist.highlighted = highlight

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "select-filter":
            return
        needle = event.value.strip().lower()
        if not needle:
            self._populate(self._items)
            return
        filtered = [
            item for item in self._items
            if needle in item[0].lower() or needle in item[1].lower()
        ]
        self._populate(filtered)

    def _confirm_highlighted(self) -> None:
        olist = self.query_one("#select-list", OptionList)
        idx = olist.highlighted
        if idx is None or idx < 0 or idx >= len(self._visible):
            if self._visible:
                self.dismiss(self._visible[0][0])
            else:
                self.dismiss(None)
            return
        self.dismiss(self._visible[idx][0])

    def on_key(self, event: Key) -> None:
        if event.key == "escape":
            event.stop()
            self.dismiss(None)
            return
        if not self._searchable:
            return
        flt = self.query_one("#select-filter", Input)
        if not flt.has_focus:
            return
        olist = self.query_one("#select-list", OptionList)
        if event.key == "down":
            event.stop()
            event.prevent_default()
            olist.action_cursor_down()
        elif event.key == "up":
            event.stop()
            event.prevent_default()
            olist.action_cursor_up()
        elif event.key == "pagedown":
            event.stop()
            event.prevent_default()
            olist.action_page_down()
        elif event.key == "pageup":
            event.stop()
            event.prevent_default()
            olist.action_page_up()
        elif event.key == "enter":
            event.stop()
            event.prevent_default()
            self._confirm_highlighted()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class AgentBridge:
    """SessionView that marshals agent events onto the Textual UI thread."""

    def __init__(self, app: "MontiApp") -> None:
        self.app = app
        self._assistant: TranscriptBlock | None = None
        self._approve_lock = threading.Lock()
        self._approve_event = threading.Event()
        self._approve_result: object = False

    def on_route(self, tier: str, provider: str, model: str) -> None:
        self.app.call_from_thread(self.app._set_route, tier, provider, model)

    def on_delta(self, text: str) -> None:
        self.app.call_from_thread(self.app._append_delta, text)

    def on_assistant_done(self) -> None:
        self.app.call_from_thread(self.app._finish_assistant)

    def on_tool_start(self, name: str) -> None:
        self.app.call_from_thread(self.app._tool_start, name)

    def on_tool_result(self, name: str, result: str) -> None:
        self.app.call_from_thread(self.app._tool_result, name, result)

    def on_wallet_fail(self, tier: str, provider: str) -> None:
        self.app.call_from_thread(
            self.app._wallet_fail, tier, provider)

    def on_error(self, message: str) -> None:
        self.app.call_from_thread(self.app._show_error, message)

    def ask_approval(self, message: str, **kwargs) -> object:
        with self._approve_lock:
            self._approve_event.clear()
            self._approve_result = False
            self.app.call_from_thread(
                self.app._request_approval, message, kwargs)
            self._approve_event.wait(timeout=600)
            return self._approve_result

    def ask_user(self, question: str, options: list[str] | None = None) -> str:
        with self._approve_lock:
            self._approve_event.clear()
            self._approve_result = ""
            self.app.call_from_thread(
                self.app._request_user_question, question, list(options or []))
            self._approve_event.wait(timeout=600)
            return str(self._approve_result or "")


class MontiApp(App):
    """Interactive Monti session."""

    CSS = MONTI_CSS
    TITLE = "Monti"
    BINDINGS = [
        ("ctrl+c", "interrupt", "Interrupt"),
        ("ctrl+d", "quit", "Quit"),
        ("shift+tab", "toggle_plan", "Plan mode"),
        ("ctrl+shift+right", "rotate_wallet", "Next wallet"),
        ("ctrl+shift+left", "rotate_wallet_prev", "Prev wallet"),
    ]

    def __init__(self, agent: TerminalAgent, proxy: ProxyApp) -> None:
        super().__init__()
        self.agent = agent
        self.proxy = proxy
        self.bridge = AgentBridge(self)
        self.agent.view = self.bridge
        self._busy = False
        self._recent_tools: list[str] = []
        self._assistant_block: AssistantBlock | TranscriptBlock | None = None
        self.bridge._assistant = None
        self._slash_matches: list[tuple[str, str]] = []
        self._popup_mode: str = "slash"  # "slash" | "file"
        self._at_start: int = 0
        self._suppress_slash_for: str | None = None
        self._cat_state: CatState = "standing"
        self._cat_tick: int = 0
        self._cat_sleep_subtick: int = 0
        self._last_activity: float = time.monotonic()
        self._cat_sleep_after: float = CAT_SLEEP_AFTER_S
        self._last_quota_sync: float = 0.0

    def compose(self) -> ComposeResult:
        with Vertical(id="root"):
            with Vertical(id="main-column"):
                yield Transcript(id="transcript")
                with Vertical(id="composer-row"):
                    yield OptionList(id="slash-menu")
                    yield Composer(id="composer")
            yield RightRail(id="right-rail")
        yield Footer()

    def on_mount(self) -> None:
        rail = self.query_one(RightRail)
        rail.set_mode(self.agent.mode, plan_mode=self.agent.plan_mode)
        rail.set_cat("standing", 0)
        self._refresh_wallet_preview()
        self._sync_context_rail()
        self._sync_tasks_rail()
        # Best-effort catalog refresh so /models sees live families.
        try:
            self.agent._ensure_catalogs()
        except Exception:  # noqa: BLE001
            pass
        transcript = self.query_one(Transcript)
        transcript.add_system(
            f"Monti · {self.agent.workspace}\n"
            "Type a message. /help · @file · Shift+Tab plan · Ctrl+Shift+←/→ wallets · Ctrl-C cancel · Ctrl-D quit.\n"
            + self.agent.automation_status())
        self.set_interval(0.11, self._tick_cat)
        self.query_one(Composer).focus()

    def _sync_tasks_rail(self) -> None:
        self.query_one(RightRail).set_tasks(format_task_rail(self.agent.tools.tasks))

    def _sync_context_rail(self) -> None:
        _, _, label = self.agent.context_summary()
        self.query_one(RightRail).set_context(label)

    def _sync_quota_rail(self, providers: list[str] | None = None,
                         current: str | None = None) -> None:
        """Refresh the quota section: active wallet's reported windows + local burn."""
        if providers is None or current is None:
            pref, _pos, _total, all_providers = self._subscription_snapshot()
            if providers is None:
                providers = all_providers
            if current is None:
                current = pref
                if not current and self.agent._last_route_key is not None:
                    current = self.agent._last_route_key[1]
        gateway = getattr(self.proxy, "gateway", None) \
            or getattr(getattr(self.agent, "app", None), "gateway", None)
        usage: dict[str, tuple[int, int]] = {}
        snapshots: dict[str, dict] = {}
        wallet_usage = getattr(gateway, "wallet_usage", None)
        if callable(wallet_usage):
            for pid in providers:
                try:
                    usage[pid] = wallet_usage(pid)
                except Exception:  # noqa: BLE001 — rail must not break the TUI
                    pass
        snapshots_fn = getattr(gateway, "rate_limit_snapshots", None)
        if callable(snapshots_fn):
            try:
                snapshots = dict(snapshots_fn())
            except Exception:  # noqa: BLE001
                snapshots = {}
        self.query_one(RightRail).set_quota(
            format_quota_lines(list(providers), current, usage, snapshots))
        self._last_quota_sync = time.monotonic()

    def _set_cat(self, state: CatState, *, reset_tick: bool = False) -> None:
        if state != self._cat_state or reset_tick:
            self._cat_state = state
            self._cat_tick = 0
            self._cat_sleep_subtick = 0
        self.query_one(RightRail).set_cat(self._cat_state, self._cat_tick)

    def _touch_activity(self) -> None:
        self._last_activity = time.monotonic()
        if not self._busy and self._cat_state != "standing":
            self._set_cat("standing", reset_tick=True)

    def _tick_cat(self) -> None:
        if time.monotonic() - self._last_quota_sync >= 5.0:
            self._sync_quota_rail()
        if self._busy:
            if self._cat_state != "thinking":
                self._set_cat("thinking", reset_tick=True)
            else:
                self._cat_tick += 1
                self.query_one(RightRail).set_cat("thinking", self._cat_tick)
            return
        idle = time.monotonic() - self._last_activity
        if idle >= self._cat_sleep_after:
            if self._cat_state != "sleeping":
                self._set_cat("sleeping", reset_tick=True)
            else:
                self._cat_sleep_subtick += 1
                if self._cat_sleep_subtick % 4 == 0:
                    self._cat_tick += 1
                    self.query_one(RightRail).set_cat("sleeping", self._cat_tick)
        elif self._cat_state != "standing":
            self._set_cat("standing", reset_tick=True)

    def _wallet_tier(self) -> str:
        """Tier used when seeding last-route after a wallet rotate."""
        if self.agent._last_route_key is not None:
            return self.agent._last_route_key[0]
        pinned = self.agent.app.router.tier_for_mode(self.agent.mode)
        if pinned is not None:
            return pinned
        for name in TIERS:
            cand, _, _, total = self.agent.app.router.current_wallet(
                name, available=self.proxy.available)
            if cand is not None and total:
                return name
        return "everyday"

    def _subscription_snapshot(self) -> tuple[str | None, int, int, list[str]]:
        router = self.agent.app.router
        providers = router.ready_subscriptions(available=self.proxy.available)
        provider, pos, total = router.current_subscription(
            available=self.proxy.available)
        return provider, pos, total, providers

    def _sync_effort_rail(self, provider: str = "", model: str = "") -> None:
        from ..models import supports_effort

        if not provider or not model:
            if self.agent._last_route_key is not None:
                _t, p, m = self.agent._last_route_key
                provider = provider or p
                model = model or m
            else:
                p, _pos, _total, _all = self._subscription_snapshot()
                if p:
                    provider = provider or p
                    cand = self.agent.app.router.model_for_subscription(provider)
                    model = model or (cand.model if cand else "")
        catalogs = getattr(self.proxy, "catalogs", None) or {}
        supported = (supports_effort(provider, model, catalogs.get(provider))
                     if provider and model else True)
        self.query_one(RightRail).set_effort(
            getattr(self.agent, "effort", "medium"), supported=supported)

    def _show_wallet(self, tier: str, provider: str, model: str) -> None:
        pref, pos, total, providers = self._subscription_snapshot()
        shown = pref or provider
        if shown and shown in providers:
            pos = providers.index(shown) + 1
            total = len(providers)
        self.agent.app.router.preferred_provider = shown
        self.query_one(RightRail).set_route(
            tier, shown, model,
            position=pos or None, total=total or None, hint=True,
            all_providers=providers)
        self._sync_effort_rail(shown, model)
        self._sync_quota_rail(providers, shown)

    def _refresh_wallet_preview(self) -> None:
        """Show the preferred subscription among every ready login."""
        provider, pos, total, providers = self._subscription_snapshot()
        if not provider:
            self._sync_effort_rail()
            return
        model = ""
        if (self.agent._last_route_key is not None
                and self.agent._last_route_key[1] == provider):
            model = self.agent._last_route_key[2]
        else:
            cand = self.agent.app.router.model_for_subscription(provider)
            model = cand.model if cand else ""
        tier = self._wallet_tier()
        self.query_one(RightRail).set_route(
            tier, provider, model,
            position=pos, total=total, hint=True,
            all_providers=providers)
        self._sync_effort_rail(provider, model)
        self._sync_quota_rail(providers, provider)

    def _set_route(self, tier: str, provider: str, model: str) -> None:
        self.agent.app.router.preferred_provider = provider
        self._show_wallet(tier, provider, model)

    def _rotate_wallet(self, steps: int = 1) -> str | None:
        """Cycle preferred subscription across every ready login."""
        if self._busy:
            return "Busy — wait for the current turn before rotating wallets."
        provider, pos, total = self.agent.app.router.rotate_subscription(
            available=self.proxy.available, steps=steps)
        if provider is None:
            return "no ready subscriptions to rotate"
        cand = self.agent.app.router.model_for_subscription(provider)
        model = cand.model if cand else ""
        # Keep last-route provider in sync so the rail model matches the wallet.
        tier = self._wallet_tier()
        if cand is not None:
            for name in TIERS:
                pool = self.agent.app.config.tiers.get(name, [])
                if any(c.provider == provider for c in pool):
                    tier = name
                    break
            self.agent._last_route_key = (tier, provider, model)
        else:
            self.agent._last_route_key = None
        self._refresh_wallet_preview()
        from .blocks import wallet_label
        return f"wallet {wallet_label(provider)} ({pos} of {total})"

    def _append_delta(self, text: str) -> None:
        if self._assistant_block is None:
            self._assistant_block = self.query_one(Transcript).begin_assistant()
            self.bridge._assistant = self._assistant_block
        self.query_one(Transcript).append_assistant(self._assistant_block, text)

    def _finish_assistant(self) -> None:
        self._assistant_block = None
        self.bridge._assistant = None

    def _tool_start(self, name: str) -> None:
        self._recent_tools.append(name)
        self.query_one(RightRail).set_tools(self._recent_tools)

    def _tool_result(self, name: str, result: str) -> None:
        self.query_one(Transcript).add_tool(name, result)
        if name == "update_tasks":
            self._sync_tasks_rail()

    def _wallet_fail(self, tier: str, provider: str) -> None:
        self.query_one(Transcript).add_system(
            f"{tier} {provider} failed — trying next wallet")

    def _show_error(self, message: str) -> None:
        self.query_one(Transcript).add_error(message)

    def _request_approval(self, message: str, kwargs: dict | None = None) -> None:
        kwargs = kwargs or {}

        def done(result: object) -> None:
            self.bridge._approve_result = result if result is not None else False
            self.bridge._approve_event.set()

        self.push_screen(
            ApproveScreen(
                message,
                action=str(kwargs.get("action") or ""),
                target=str(kwargs.get("target") or ""),
                widenable=bool(kwargs.get("widenable")),
            ),
            done,
        )

    def _request_user_question(self, question: str, options: list[str]) -> None:
        def done(answer: str | None) -> None:
            self.bridge._approve_result = answer or ""
            self.bridge._approve_event.set()

        self.push_screen(AskUserScreen(question, options), done)

    def _popup_active(self) -> bool:
        if not self._slash_matches:
            return False
        try:
            return bool(self.query_one("#slash-menu", OptionList).display)
        except Exception:
            return False

    def _hide_slash_menu(self) -> None:
        self._slash_matches = []
        menu = self.query_one("#slash-menu", OptionList)
        menu.clear_options()
        menu.display = False

    def _update_slash_menu(self, text: str) -> None:
        from .blocks import extract_at_token, match_slash_commands, match_workspace_files

        menu = self.query_one("#slash-menu", OptionList)
        # 1) Slash command completion at start of single-line input.
        if text.startswith("/") and "\n" not in text:
            extras = [
                (cmd.name, f"{cmd.description} (custom)")
                for cmd in getattr(self.agent, "custom_commands", {}).values()
            ]
            matches = match_slash_commands(text, extra_commands=extras)
            if matches:
                self._popup_mode = "slash"
                self._slash_matches = matches
                menu.clear_options()
                for cmd, desc in matches:
                    menu.add_option(Option(f"{cmd:<14} {desc}", id=cmd))
                menu.highlighted = 0
                menu.display = True
                return
        # 2) @file path completion anywhere in composer.
        at_hit = extract_at_token(text)
        if at_hit is not None:
            start_idx, needle = at_hit
            files = match_workspace_files(self.agent.workspace, needle)
            if files:
                self._popup_mode = "file"
                self._at_start = start_idx
                self._slash_matches = [(f, "workspace file") for f in files]
                menu.clear_options()
                for rel in files:
                    menu.add_option(Option(f"@{rel}", id=rel))
                menu.highlighted = 0
                menu.display = True
                return
        self._hide_slash_menu()

    def _highlighted_slash_command(self) -> str | None:
        if not self._slash_matches:
            return None
        menu = self.query_one("#slash-menu", OptionList)
        idx = menu.highlighted
        if idx is None or idx < 0 or idx >= len(self._slash_matches):
            return self._slash_matches[0][0]
        return self._slash_matches[idx][0]

    def _apply_slash_completion(self, item: str, *, execute: bool) -> None:
        composer = self.query_one(Composer)
        mode = self._popup_mode
        self._hide_slash_menu()
        if mode == "file":
            prefix = composer.value[: self._at_start]
            filled = f"{prefix}@{item} "
            self._suppress_slash_for = filled
            composer.value = filled
            composer.cursor_position = len(filled)
            composer.focus()
            return
        if item == "/allow" or not execute:
            filled = f"{item} " if item == "/allow" else item
            self._suppress_slash_for = filled
            composer.value = filled
            composer.cursor_position = len(filled)
            composer.focus()
            return
        self._suppress_slash_for = None
        composer.value = ""
        composer.pending_paste = False
        if not self._busy:
            self._handle_slash(item)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "composer":
            return
        self._touch_activity()
        val = event.text_area.text
        if self._suppress_slash_for is not None:
            if val == self._suppress_slash_for:
                self._suppress_slash_for = None
                return
            self._suppress_slash_for = None
        self._update_slash_menu(val)

    def _handle_popup_key(self, event: Key) -> bool:
        """Handle navigation/selection while the slash or @file popup is open."""
        if not self._popup_active():
            return False
        menu = self.query_one("#slash-menu", OptionList)
        if event.key == "down":
            event.stop()
            event.prevent_default()
            menu.action_cursor_down()
            return True
        if event.key == "up":
            event.stop()
            event.prevent_default()
            menu.action_cursor_up()
            return True
        if event.key == "tab":
            item = self._highlighted_slash_command()
            if item:
                event.stop()
                event.prevent_default()
                self._apply_slash_completion(item, execute=False)
                return True
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            self._hide_slash_menu()
            return True
        if event.key == "enter":
            item = self._highlighted_slash_command()
            if item:
                event.stop()
                event.prevent_default()
                self._apply_slash_completion(item, execute=True)
                return True
        return False

    def on_key(self, event: Key) -> None:
        self._touch_activity()
        composer = self.query_one(Composer)
        if composer.has_focus:
            self._handle_popup_key(event)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "slash-menu":
            return
        item = event.option.id
        if item:
            self._apply_slash_completion(str(item), execute=True)

    def _start_turn(self, text: str, *, pasted: bool = False) -> None:
        transcript = self.query_one(Transcript)
        transcript.add_user(text, pasted=pasted)
        self._busy = True
        self._set_cat("thinking", reset_tick=True)
        prompt = text

        def work() -> None:
            worker = get_current_worker()
            try:
                self.agent.turn(prompt)
            except TurnCancelled:
                self.call_from_thread(
                    self.query_one(Transcript).add_system, "Turn cancelled.")
            except (RouterError, HttpStatusError, OSError, ValueError) as exc:
                if not worker.is_cancelled:
                    self.bridge.on_error(str(exc))
            finally:
                self.call_from_thread(self._turn_done)

        self.run_worker(work, exclusive=True, thread=True)

    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        composer = self.query_one(Composer)
        self._hide_slash_menu()
        self._touch_activity()
        text = event.value.strip()
        pasted = composer.pending_paste
        composer.pending_paste = False
        composer.value = ""
        if not text or self._busy:
            return
        composer.push_history(text)
        if text.startswith("/"):
            self._handle_slash(text)
            return
        self._start_turn(text, pasted=pasted)

    def _turn_done(self) -> None:
        self._busy = False
        self._assistant_block = None
        self.bridge._assistant = None
        self._last_activity = time.monotonic()
        self._set_cat("standing", reset_tick=True)
        self._refresh_wallet_preview()
        self._sync_context_rail()
        self.query_one(Composer).focus()

    def _handle_slash(self, prompt: str) -> None:
        command, _, argument = prompt.partition(" ")
        argument = argument.strip()
        transcript = self.query_one(Transcript)
        rail = self.query_one(RightRail)
        if command in ("/exit", "/quit"):
            self.exit()
            return
        if command == "/help":
            transcript.add_system(
                "/mode [auto|everyday|moderate|high|very-high|…]\n"
                "/models [N|name]  (wallet-agnostic; auto-picks subscription)\n"
                "/effort [low|medium|high|max]  (default medium)\n"
                "/wallet [N|name|next|prev]  (Ctrl+Shift+←/→)\n"
                "/plan [on|off]    (Shift+Tab toggles read-only Plan mode)\n"
                "/compact          (summarize older turns to free context)\n"
                "/undo             (rewind last turn & restore edited files)\n"
                "/sessions [id]    (resume saved sessions)\n"
                "/skills           (list available Agent Skills)\n"
                "/skill <name> [task]  (load a skill, then run the task)\n"
                "/tasks            (show the session task list)\n"
                "/mcp              (show connected MCP servers & tools)\n"
                "/trust            (approve current workspace hooks & MCP config)\n"
                "/permissions  /allow action(target)\n"
                "/status  /clear  /exit  (Shift+Enter newline · @file · Ctrl-C cancel)")
            return
        if command == "/trust":
            try:
                transcript.add_system(self.agent.trust_workspace())
            except (OSError, ValueError) as exc:
                transcript.add_error(str(exc))
            return
        if command == "/permissions":
            transcript.add_system(
                self.agent.permissions.summary() + "\n" + self.agent.automation_status())
            return
        if command == "/allow":
            if not argument:
                transcript.add_error(
                    "Usage: /allow read_file(/path) | write_file(/path) | "
                    "read_url(host) | command(prefix) | mcp(server:tool)")
                return
            try:
                from ..permissions import parse_rule
                rule = parse_rule(argument.strip())
                self.agent.permissions.grant_session(rule.action, rule.target)
                transcript.add_system(f"session allow {rule.raw}")
            except ValueError as exc:
                transcript.add_error(str(exc))
            return
        if command == "/clear":
            self.agent.clear()
            self._recent_tools.clear()
            rail.set_tools([])
            self._sync_context_rail()
            self._sync_tasks_rail()
            for child in list(transcript.children):
                child.remove()
            transcript.add_system("Conversation cleared.")
            return
        if command == "/plan":
            arg = argument.strip().lower()
            on = None if not arg else arg in ("on", "1", "true", "yes")
            note = self.agent.toggle_plan_mode(on)
            rail.set_mode(self.agent.mode, plan_mode=self.agent.plan_mode)
            transcript.add_system(note)
            return
        if command == "/compact":
            note = self.agent.compact(use_model=True)
            self._sync_context_rail()
            transcript.add_system(note)
            return
        if command in ("/undo", "/rewind"):
            try:
                note = self.agent.undo_last_turn()
            except ValueError as exc:
                transcript.add_error(str(exc))
                return
            self._sync_context_rail()
            transcript.add_system(note)
            return
        if command == "/sessions":
            if argument:
                try:
                    note = self.agent.resume_session(argument)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                    return
                rail.set_mode(self.agent.mode, plan_mode=self.agent.plan_mode)
                self._refresh_wallet_preview()
                self._sync_context_rail()
                self._sync_tasks_rail()
                transcript.add_system(note)
                return
            self._open_sessions_picker()
            return
        if command == "/mcp":
            transcript.add_system(
                self.agent.automation_status() + "\n" + self.agent.mcp.summary())
            return
        if command == "/skills":
            transcript.add_system(self.agent.skills_summary())
            return
        if command == "/tasks":
            transcript.add_system(self.agent.tasks_summary())
            return
        if command == "/skill":
            skill_name, _, rest = argument.partition(" ")
            if not skill_name.strip():
                transcript.add_error(
                    "Usage: /skill <name> [task]\n" + self.agent.skills_summary())
                return
            try:
                expanded = self.agent.skill_turn_prompt(skill_name.strip(), rest)
            except ValueError as exc:
                transcript.add_error(str(exc))
                return
            self._start_turn(expanded)
            return
        if command == "/wallet":
            # Bare /wallet opens the scrollable picker; next/prev/name stay inline.
            arg = argument.strip().lower()
            if not arg:
                self._open_wallet_picker()
                return
            if arg in ("next", "n", "+"):
                note = self._rotate_wallet(1)
            elif arg in ("prev", "previous", "p", "-"):
                note = self._rotate_wallet(-1)
            else:
                try:
                    note = self.agent.select_wallet(argument)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                    return
            rail.set_mode(self.agent.mode)
            self._refresh_wallet_preview()
            if note:
                transcript.add_system(note)
            return
        if command == "/mode":
            if not argument:
                self._open_mode_picker()
                return
            try:
                note = self.agent.select_mode(argument)
            except ValueError as exc:
                transcript.add_error(str(exc))
                return
            rail.set_mode(self.agent.mode)
            self._refresh_wallet_preview()
            transcript.add_system(note)
            return
        if command in ("/models", "/model"):
            if not argument:
                self._open_model_picker()
                return
            try:
                note = self.agent.select_model(argument)
            except ValueError as exc:
                transcript.add_error(str(exc))
                return
            rail.set_mode(self.agent.mode)
            self._refresh_wallet_preview()
            transcript.add_system(note)
            return
        if command == "/effort":
            if not argument:
                self._open_effort_picker()
                return
            try:
                note = self.agent.select_effort(argument)
            except ValueError as exc:
                transcript.add_error(str(exc))
                return
            self._sync_effort_rail()
            transcript.add_system(note)
            return
        if command == "/status":
            rail.set_mode(self.agent.mode, plan_mode=self.agent.plan_mode)
            self._refresh_wallet_preview()
            self._sync_context_rail()
            _, _, ctx = self.agent.context_summary()
            transcript.add_system(
                f"context: {ctx} · plan: {'on' if self.agent.plan_mode else 'off'}\n"
                + self.agent.select_mode("") + "\n"
                + self.agent.select_wallet("") + "\n"
                + self.agent.select_effort("") + "\n"
                + self.agent.format_models_menu())
            return
        expanded = self.agent.expand_custom_command(command, argument)
        if expanded is not None:
            self._start_turn(expanded)
            return
        transcript.add_error("Unknown command. Type /help.")

    def _open_model_picker(self) -> None:
        choices = self.agent.ready_model_options()
        transcript = self.query_one(Transcript)
        if not choices:
            transcript.add_error("No ready models. Run `monti login` / `monti doctor`.")
            return
        items: list[tuple[str, str]] = []
        for choice in choices:
            wallets = ", ".join(sorted({opt[1] for opt in choice["options"]}))
            items.append((choice["key"], f"{choice['label']}  ({wallets})"))
        current = self.agent.app.router.preferred_model_key

        def _apply(picked: str | None) -> None:
            if picked:
                try:
                    note = self.agent.select_model(picked)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                else:
                    rail = self.query_one(RightRail)
                    rail.set_mode(self.agent.mode)
                    self._refresh_wallet_preview()
                    transcript.add_system(note)
            self.query_one(Composer).focus()

        self.push_screen(
            SelectScreen("Select model", items, current=current,
                         subtitle="wallet auto-picks the least-used subscription",
                         searchable=True),
            _apply,
        )

    def _open_effort_picker(self) -> None:
        from ..models import EFFORT_LEVELS

        items = [(level, level) for level in EFFORT_LEVELS]
        transcript = self.query_one(Transcript)

        def _apply(picked: str | None) -> None:
            if picked:
                try:
                    note = self.agent.select_effort(picked)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                else:
                    self._sync_effort_rail()
                    transcript.add_system(note)
            self.query_one(Composer).focus()

        self.push_screen(
            SelectScreen("Select effort", items, current=self.agent.effort,
                         subtitle="default: medium", searchable=False),
            _apply,
        )

    def _open_wallet_picker(self) -> None:
        from .blocks import wallet_label

        providers = self.agent.app.router.ready_subscriptions(
            available=self.proxy.available)
        transcript = self.query_one(Transcript)
        if not providers:
            transcript.add_error("no ready subscriptions")
            return
        pref, _pos, _total = self.agent.app.router.current_subscription(
            available=self.proxy.available)
        items = [(pid, f"{wallet_label(pid)}  ({pid})") for pid in providers]

        def _apply(picked: str | None) -> None:
            if picked:
                try:
                    note = self.agent.select_wallet(picked)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                else:
                    self.query_one(RightRail).set_mode(self.agent.mode)
                    self._refresh_wallet_preview()
                    transcript.add_system(note)
            self.query_one(Composer).focus()

        self.push_screen(
            SelectScreen("Select wallet", items, current=pref,
                         subtitle="Ctrl+Shift+←/→ also rotates", searchable=False),
            _apply,
        )

    def _open_mode_picker(self) -> None:
        from ..config import MODES

        items = [(mode, mode) for mode in MODES]
        transcript = self.query_one(Transcript)

        def _apply(picked: str | None) -> None:
            if picked:
                try:
                    note = self.agent.select_mode(picked)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                else:
                    self.query_one(RightRail).set_mode(self.agent.mode)
                    self._refresh_wallet_preview()
                    transcript.add_system(note)
            self.query_one(Composer).focus()

        self.push_screen(
            SelectScreen("Select mode", items, current=self.agent.mode,
                         searchable=False),
            _apply,
        )

    def _open_sessions_picker(self) -> None:
        sessions = self.agent.session_store.list_sessions(workspace=self.agent.workspace)
        if not sessions:
            sessions = self.agent.session_store.list_sessions(workspace=None)
        transcript = self.query_one(Transcript)
        if not sessions:
            transcript.add_system("No saved sessions yet.")
            return
        items = [
            (s.session_id, f"{s.session_id[:8]} · ({s.turns}t) {s.title}")
            for s in sessions
        ]

        def _apply(picked: str | None) -> None:
            if picked:
                try:
                    note = self.agent.resume_session(picked)
                except ValueError as exc:
                    transcript.add_error(str(exc))
                else:
                    self.query_one(RightRail).set_mode(
                        self.agent.mode, plan_mode=self.agent.plan_mode)
                    self._refresh_wallet_preview()
                    self._sync_context_rail()
                    self._sync_tasks_rail()
                    transcript.add_system(note)
            self.query_one(Composer).focus()

        self.push_screen(
            SelectScreen("Resume session", items, current=self.agent.session,
                         subtitle="recent saved sessions", searchable=True),
            _apply,
        )

    def action_toggle_plan(self) -> None:
        note = self.agent.toggle_plan_mode()
        self.query_one(RightRail).set_mode(
            self.agent.mode, plan_mode=self.agent.plan_mode)
        self.query_one(Transcript).add_system(note)

    def action_interrupt(self) -> None:
        if self._busy:
            self.agent.cancel()
            # Unblock any open approval or ask_user modal cleanly.
            if isinstance(self.screen, (ApproveScreen, AskUserScreen)):
                self.screen.dismiss(False if isinstance(self.screen, ApproveScreen) else "")
            self.bridge._approve_result = False
            self.bridge._approve_event.set()
            self.query_one(Transcript).add_system("Cancelling current turn…")
        else:
            self.query_one(Transcript).add_system("Use /exit or Ctrl-D to quit.")

    def action_rotate_wallet(self) -> None:
        note = self._rotate_wallet(1)
        if note:
            self.query_one(Transcript).add_system(note)

    def action_rotate_wallet_prev(self) -> None:
        note = self._rotate_wallet(-1)
        if note:
            self.query_one(Transcript).add_system(note)


def should_use_tui(*, plain: bool, has_prompt: bool) -> bool:
    """Interactive TTY sessions use the TUI unless --plain / NO_COLOR / no textual."""
    import os
    import sys

    if plain or has_prompt:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    try:
        import textual  # noqa: F401
    except ImportError:
        return False
    return True


def run_tui(agent: TerminalAgent, proxy: ProxyApp) -> int:
    app = MontiApp(agent, proxy)
    app.run()
    return 0
