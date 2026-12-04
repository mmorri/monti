"""Textual Monti session: Grok-style blocks + OpenCode-style right rail."""

from __future__ import annotations

import threading

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from ..agent import TerminalAgent
from ..config import TIERS
from ..errors import RouterError
from ..http import HttpStatusError
from ..proxy import ProxyApp
from .theme import MONTI_CSS
from .widgets import Composer, RightRail, Transcript, TranscriptBlock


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
            yield Static(self.message[:2000], id="approve-body")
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


class MontiApp(App):
    """Interactive Monti session."""

    CSS = MONTI_CSS
    TITLE = "Monti"
    BINDINGS = [
        ("ctrl+c", "interrupt", "Interrupt"),
        ("ctrl+d", "quit", "Quit"),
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
        self._assistant_block: TranscriptBlock | None = None
        self.bridge._assistant = None
        self._slash_matches: list[tuple[str, str]] = []
        self._suppress_slash_for: str | None = None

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
        rail.set_mode(self.agent.mode)
        rail.set_effort(getattr(self.agent, "effort", "medium"))
        self._refresh_wallet_preview()
        # Best-effort catalog refresh so /models sees live families.
        try:
            self.agent._ensure_catalogs()
        except Exception:  # noqa: BLE001
            pass
        transcript = self.query_one(Transcript)
        transcript.add_system(
            f"Monti · {self.agent.workspace}\n"
            "Type a message. /help · Ctrl+Shift+←/→ rotates wallets · Ctrl-D quits.")
        self.query_one(Composer).focus()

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
        self.agent.app.router._preferred_provider = shown
        self.query_one(RightRail).set_route(
            tier, shown, model,
            position=pos or None, total=total or None, hint=True,
            all_providers=providers)
        self._sync_effort_rail(shown, model)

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

    def _set_route(self, tier: str, provider: str, model: str) -> None:
        self.agent.app.router._preferred_provider = provider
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

    def _hide_slash_menu(self) -> None:
        self._slash_matches = []
        menu = self.query_one("#slash-menu", OptionList)
        menu.clear_options()
        menu.display = False

    def _update_slash_menu(self, text: str) -> None:
        from .blocks import match_slash_commands

        matches = match_slash_commands(text)
        menu = self.query_one("#slash-menu", OptionList)
        if not matches:
            self._hide_slash_menu()
            return
        self._slash_matches = matches
        menu.clear_options()
        for cmd, desc in matches:
            menu.add_option(Option(f"{cmd:<14} {desc}", id=cmd))
        menu.highlighted = 0
        menu.display = True

    def _highlighted_slash_command(self) -> str | None:
        if not self._slash_matches:
            return None
        menu = self.query_one("#slash-menu", OptionList)
        idx = menu.highlighted
        if idx is None or idx < 0 or idx >= len(self._slash_matches):
            return self._slash_matches[0][0]
        return self._slash_matches[idx][0]

    def _apply_slash_completion(self, cmd: str, *, execute: bool) -> None:
        composer = self.query_one(Composer)
        self._hide_slash_menu()
        if cmd == "/allow" or not execute:
            filled = f"{cmd} " if cmd == "/allow" else cmd
            self._suppress_slash_for = filled
            composer.value = filled
            composer.cursor_position = len(filled)
            composer.focus()
            return
        self._suppress_slash_for = None
        composer.value = ""
        composer.pending_paste = False
        if not self._busy:
            self._handle_slash(cmd)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "composer":
            return
        if self._suppress_slash_for is not None:
            if event.value == self._suppress_slash_for:
                self._suppress_slash_for = None
                return
            self._suppress_slash_for = None
        self._update_slash_menu(event.value)

    def on_key(self, event: Key) -> None:
        if not self._slash_matches:
            return
        composer = self.query_one(Composer)
        if not composer.has_focus:
            return
        menu = self.query_one("#slash-menu", OptionList)
        if not menu.display:
            return
        if event.key == "down":
            event.stop()
            event.prevent_default()
            menu.action_cursor_down()
        elif event.key == "up":
            event.stop()
            event.prevent_default()
            menu.action_cursor_up()
        elif event.key == "tab":
            cmd = self._highlighted_slash_command()
            if cmd:
                event.stop()
                event.prevent_default()
                self._apply_slash_completion(cmd, execute=False)
        elif event.key == "escape":
            event.stop()
            event.prevent_default()
            self._hide_slash_menu()
        elif event.key == "enter":
            cmd = self._highlighted_slash_command()
            if cmd:
                event.stop()
                event.prevent_default()
                self._apply_slash_completion(cmd, execute=True)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "slash-menu":
            return
        cmd = event.option.id
        if cmd:
            self._apply_slash_completion(str(cmd), execute=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        composer = self.query_one(Composer)
        self._hide_slash_menu()
        text = event.value.strip()
        pasted = composer.pending_paste
        composer.pending_paste = False
        composer.value = ""
        if not text or self._busy:
            return
        if text.startswith("/"):
            self._handle_slash(text)
            return
        transcript = self.query_one(Transcript)
        transcript.add_user(text, pasted=pasted)
        self._busy = True
        prompt = text

        def work() -> None:
            worker = get_current_worker()
            try:
                self.agent.turn(prompt)
            except (RouterError, HttpStatusError, OSError, ValueError) as exc:
                if not worker.is_cancelled:
                    self.bridge.on_error(str(exc))
            finally:
                self.call_from_thread(self._turn_done)

        self.run_worker(work, exclusive=True, thread=True)

    def _turn_done(self) -> None:
        self._busy = False
        self._assistant_block = None
        self.bridge._assistant = None
        self._refresh_wallet_preview()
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
                "/model  [N|name]\n"
                "/effort [low|medium|high|max]  (default medium)\n"
                "/wallet [N|name|next|prev]  (Ctrl+Shift+←/→)\n"
                "/permissions  /allow action(target)\n"
                "/status  /clear  /plain note: use monti --plain for classic REPL\n"
                "/exit")
            return
        if command == "/permissions":
            transcript.add_system(self.agent.permissions.summary())
            return
        if command == "/allow":
            if not argument:
                transcript.add_error(
                    "Usage: /allow read_file(/path) | write_file(/path) | "
                    "read_url(host) | command(prefix)")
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
            for child in list(transcript.children):
                child.remove()
            transcript.add_system("Conversation cleared.")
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
            rail.set_mode(self.agent.mode)
            self._refresh_wallet_preview()
            transcript.add_system(
                self.agent.select_mode("") + "\n"
                + self.agent.select_wallet("") + "\n"
                + self.agent.select_effort("") + "\n"
                + self.agent.format_models_menu())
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
        current = self.agent.app.router._preferred_model_key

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

    def action_interrupt(self) -> None:
        if self._busy:
            self.query_one(Transcript).add_system(
                "Interrupt requested — wait for the current model call or deny the approval.")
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
