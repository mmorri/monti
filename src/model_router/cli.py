"""Monti terminal coding assistant and subscription management commands."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from . import __version__
from .config import RouterConfig
from .errors import NoSubscriptionAuth, RouterError
from .http import HttpStatusError, now_ms
from .providers import REGISTRY, create
from .store import TokenStore

DEFAULT_CONFIG = Path("config.yaml")


def _user_config() -> Path:
    return Path.home() / ".config" / "model-router" / "config.yaml"


def _config_path(explicit: str | None) -> Path | None:
    """Explicit path wins; then ./config.yaml; then the user config."""
    if explicit:
        return Path(explicit)
    if DEFAULT_CONFIG.exists():
        return DEFAULT_CONFIG.resolve()
    if _user_config().exists():
        return _user_config()
    return None


def _store() -> TokenStore:
    return TokenStore()


def cmd_login(args) -> int:
    provider = create(args.provider)
    try:
        creds = provider.login(open_browser=not args.no_browser)
    except (RouterError, HttpStatusError) as exc:
        print(f"login failed: {exc}", file=sys.stderr)
        return 1
    path = _store().save(args.provider, creds)
    print(f"[{args.provider}] saved to {path} (mode 0600)")
    if creds.account_id or creds.email:
        print(f"[{args.provider}] account: {creds.email or creds.account_id}")
    return 0


def cmd_logout(args) -> int:
    if _store().clear(args.provider):
        print(f"[{args.provider}] logged out")
        return 0
    print(f"[{args.provider}] no stored credentials", file=sys.stderr)
    return 1


def _token_status(creds) -> str:
    if not creds:
        return "unreadable"
    extra = creds.extra or {}
    if extra.get("plan"):
        return "plan key"
    if not creds.expires:
        return "active"
    remaining_s = (creds.expires - now_ms()) // 1000
    if remaining_s > 0:
        if remaining_s >= 3600:
            return f"valid ({remaining_s // 3600}h{(remaining_s % 3600) // 60:02d}m left)"
        if remaining_s >= 60:
            return f"valid ({remaining_s // 60}m left)"
        return f"valid ({remaining_s}s left)"
    return "expired (refreshable)" if creds.refresh else "expired (re-login required)"


def cmd_status(_args) -> int:
    store = _store()
    providers = store.providers()
    if not providers:
        print("no subscription auth stored")
        return 1
    for provider_id in providers:
        creds = store.load(provider_id)
        identity = ""
        if creds:
            identity = creds.email or creds.account_id or ""
        state = _token_status(creds)
        who = f" ({identity})" if identity else ""
        print(f"{provider_id}: logged in{who} · {state}")
    return 0


def cmd_trust(args) -> int:
    from .trust import WorkspaceTrust

    workspace = Path(args.workspace).expanduser().resolve()
    store = WorkspaceTrust()
    if args.revoke:
        if store.revoke(workspace):
            print(f"Revoked workspace automation trust: {workspace}")
            return 0
        print("Workspace automation was not trusted.", file=sys.stderr)
        return 1
    try:
        fingerprints = store.trust(workspace)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Trusted workspace automation: {workspace}")
    for name in sorted(fingerprints):
        print(f"  approved .monti/{name} (SHA-256 {fingerprints[name][:12]}…)")
    print("Changing either file requires approval again.")
    return 0


def _refresh_catalogs(*, force: bool = False) -> dict[str, list[str]]:
    """Best-effort TTL catalog refresh for logged-in subscriptions."""
    from .catalog import ensure_catalogs

    try:
        return ensure_catalogs(_store(), force=force)
    except Exception:  # noqa: BLE001 — catalogs are best-effort
        return {}


def cmd_serve(args) -> int:
    from .proxy import ProxyApp, serve

    try:
        config = load_config(args.config)
    except (ValueError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    if args.port:
        config.port = args.port
    _refresh_catalogs()
    app = ProxyApp(config)
    try:
        server = serve(app, port=config.port)
    except NoSubscriptionAuth as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()
    return 0


def load_config(path: str | None) -> RouterConfig:
    return RouterConfig.load(_config_path(path))


def _print_catalog(gateway, store, provider_id: str, indent: str = "  ",
                   *, show_all: bool = False, label: bool = False,
                   file=None) -> None:
    """Best-effort live model listing for a logged-in provider."""
    creds = store.load(provider_id)
    if not creds:
        return
    try:
        models = gateway.provider_for(provider_id).list_models(creds)
    except Exception:  # noqa: BLE001 — catalog is best-effort
        models = []
    prefix = f"{indent}{provider_id}: " if label else f"{indent}models: "
    out = file or sys.stdout
    if models:
        if show_all or len(models) <= 8:
            print(f"{prefix}{', '.join(models)}", file=out)
        else:
            shown = ", ".join(models[:8])
            print(f"{prefix}{shown} (+{len(models) - 8} more; use --all)", file=out)
    else:
        print(f"{prefix}catalog unavailable for this provider", file=out)


def cmd_models(args) -> int:
    from .catalog import cache_age_s, ensure_catalogs
    from .config import TIERS
    from .gateway import Gateway
    from .models import coding_families
    try:
        config = load_config(args.config)
        gateway = Gateway(config, _store())
        store = gateway.store
        show_all = bool(getattr(args, "all", False))
        catalogs = ensure_catalogs(store, force=True)
        ready_providers: list[str] = []
        seen: set[str] = set()
        for tier, entry in gateway.tier_status().items():
            ready = [c for c in entry["candidates"] if c["ok"]]
            if ready:
                print(f"{tier}: " + " · ".join(
                    f"{c['provider']}/{c['model']}" for c in ready))
                for candidate in ready:
                    pid = candidate["provider"]
                    if pid not in seen:
                        seen.add(pid)
                        ready_providers.append(pid)
            else:
                reasons = "; ".join(
                    f"{c['provider']}: {c['transport']}" for c in entry["candidates"]
                ) or "no candidates configured"
                print(f"{tier}: disabled ({reasons})")
        if config.classifier:
            clf_ready = [f"{c.provider}/{c.model}" for c in config.classifier
                         if store.load(c.provider)]
            if clf_ready:
                print(f"classifier: {' -> '.join(clf_ready)}")
            else:
                print("classifier: heuristic fallback (no classifier wallets logged in)")
        pooled = {c.provider for tier in TIERS
                  for c in gateway.config.tiers.get(tier, [])}
        unpooled = [p for p in store.providers() if p not in pooled]
        for provider_id in unpooled:
            print(f"logged in (not in any tier pool): {provider_id}")
            if provider_id not in seen:
                seen.add(provider_id)
                ready_providers.append(provider_id)
        age = cache_age_s(store=store)
        age_note = (f" (cache age {int(age)}s)" if age is not None else "")
        if ready_providers or catalogs:
            print(f"\nLive catalogs{age_note}:")
            for provider_id in ready_providers or sorted(catalogs):
                models = catalogs.get(provider_id) or []
                if show_all:
                    if models:
                        print(f"  {provider_id}: {', '.join(models)}")
                    else:
                        print(f"  {provider_id}: catalog unavailable for this provider")
                else:
                    families = coding_families(models)
                    if families:
                        if len(families) <= 8:
                            print(f"  {provider_id}: {', '.join(families)}")
                        else:
                            shown = ", ".join(families[:8])
                            print(f"  {provider_id}: {shown} (+{len(families) - 8} more; use --all)")
                    else:
                        print(f"  {provider_id}: catalog unavailable for this provider")
        print("Modes: auto, everyday, moderate, high, very-high, weak-first-escalate")
        print("Effort: low | medium | high | max  (default medium; /effort in chat)")
        return 0
    except (ValueError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    records: list[dict] = []
    for line in path.read_text("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * pct)))
    return ordered[idx]


def cmd_stats(args) -> int:
    try:
        config = load_config(args.config)
    except (ValueError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    if args.log_dir:
        log_dir = Path(args.log_dir).expanduser()
    elif config.log_dir:
        log_dir = Path(config.log_dir).expanduser()
    else:
        log_dir = Path.home() / ".config" / "model-router" / "logs"

    requests = _read_jsonl(log_dir / "requests.jsonl")
    classifications = _read_jsonl(log_dir / "classifications.jsonl")
    if args.last is not None:
        if args.last < 1:
            print("error: --last must be positive", file=sys.stderr)
            return 1
        requests = requests[-args.last:]
        classifications = classifications[-args.last:]

    if not requests and not classifications:
        print(f"No logs found in {log_dir}")
        return 0

    if requests:
        total = len(requests)
        ok = sum(1 for r in requests if r.get("ok"))
        failed = total - ok
        rotated = sum(1 for r in requests if r.get("attempts"))
        escalated = sum(1 for r in requests if r.get("escalated"))
        latencies = [int(r["latency_ms"]) for r in requests
                     if isinstance(r.get("latency_ms"), (int, float))]
        print(f"Requests: {total} total · {ok} ok · {failed} failed"
              + (f" · {rotated} rotated" if rotated else "")
              + (f" · {escalated} escalated" if escalated else ""))
        if latencies:
            avg = sum(latencies) // len(latencies)
            p95 = _percentile(latencies, 0.95)
            print(f"Latency : avg {avg}ms · p95 {p95}ms")
        by_tier = Counter(r.get("tier") for r in requests if r.get("tier"))
        if by_tier:
            parts = ", ".join(f"{t}={by_tier[t]}" for t in ("everyday", "moderate", "high", "very_high")
                              if by_tier.get(t))
            extra = ", ".join(f"{t}={n}" for t, n in by_tier.items()
                              if t not in ("everyday", "moderate", "high", "very_high"))
            summary = ", ".join(p for p in (parts, extra) if p)
            print(f"Tiers   : {summary}")
        by_provider = Counter(r.get("provider") for r in requests if r.get("provider"))
        if by_provider:
            parts = ", ".join(f"{p}={n}" for p, n in by_provider.most_common())
            print(f"Wallets : {parts}")
        prompt_tok = sum(int((r.get("usage") or {}).get("prompt_tokens") or 0) for r in requests)
        comp_tok = sum(int((r.get("usage") or {}).get("completion_tokens") or 0) for r in requests)
        total_tok = sum(int((r.get("usage") or {}).get("total_tokens") or 0) for r in requests)
        if total_tok or prompt_tok or comp_tok:
            total_tok = total_tok or (prompt_tok + comp_tok)
            print(f"Tokens  : {total_tok:,} total ({prompt_tok:,} prompt · {comp_tok:,} completion)")

    if classifications:
        sources = Counter(c.get("source", "unknown") for c in classifications)
        verdicts = Counter(c.get("verdict", "unknown") for c in classifications)
        clf_lat = [int(c["latency_ms"]) for c in classifications
                   if isinstance(c.get("latency_ms"), (int, float))]
        src_str = ", ".join(f"{s}={n}" for s, n in sources.most_common())
        ver_str = ", ".join(f"{v}={verdicts[v]}" for v in ("trivial", "easy", "medium", "hard")
                            if verdicts.get(v))
        avg_clf = (sum(clf_lat) // len(clf_lat)) if clf_lat else 0
        print(f"Classifier: {len(classifications)} total ({src_str}) · avg {avg_clf}ms"
              + (f" · {ver_str}" if ver_str else ""))
    return 0


def cmd_eval(args) -> int:
    from .evaluation import (
        classification_report,
        execute_tasks,
        load_tasks,
        write_results,
    )

    try:
        tasks = load_tasks(Path(args.dataset).expanduser())
        if args.limit is not None:
            if args.limit < 1:
                raise ValueError("--limit must be positive")
            tasks = tasks[:args.limit]
        if not 0 <= args.min_accuracy <= 1:
            raise ValueError("--min-accuracy must be between 0 and 1")
        report: dict = {"classification": classification_report(tasks)}
        classification = report["classification"]
        print(f"Heuristic classifier: {classification['correct']}/{classification['total']} "
              f"correct ({classification['accuracy']:.1%})")
        if args.show_errors:
            for result in classification["results"]:
                if not result["ok"]:
                    print(f"  {result['id']}: expected {result['expected']}, "
                          f"got {result['actual']}")
        if args.execute:
            executable = [task for task in tasks if task.check]
            if not executable:
                raise ValueError("no selected tasks define a verifier check")
            report["live"] = execute_tasks(
                load_config(args.config),
                tasks,
                modes=args.mode or ["auto"],
                max_steps=args.max_steps,
            )
            for mode, summary in report["live"]["summary"].items():
                print(f"{mode}: {summary['successes']}/{summary['total']} passed "
                      f"({summary['success_rate']:.1%}) · "
                      f"avg {summary['average_latency_ms']:.0f}ms · "
                      f"p95 {summary['p95_latency_ms']:.0f}ms · "
                      f"{summary['tokens']} tokens · "
                      f"{summary['rotations']} rotations · "
                      f"{summary['escalations']} escalations")
        if args.output:
            write_results(Path(args.output).expanduser(), report)
        return 0 if classification["accuracy"] >= args.min_accuracy else 1
    except (OSError, ValueError) as exc:
        print(f"evaluation error: {exc}", file=sys.stderr)
        return 1


def cmd_chat(args) -> int:
    from contextlib import redirect_stdout
    from .agent import TerminalAgent
    from .config import TIERS, Tier
    from .proxy import ProxyApp
    from .router import _normalize_mode

    try:
        config = load_config(args.config)
        workspace = Path(args.workspace).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError(f"workspace is not a directory: {workspace}")
        if args.max_steps < 1:
            raise ValueError("--max-steps must be positive")
        if args.model:
            provider, separator, model = args.model.partition("/")
            if not separator or provider not in REGISTRY or not model:
                raise ValueError("--model must be provider/model")
            tier_key = args.tier.replace("-", "_")
            if tier_key not in TIERS:
                raise ValueError("--tier must be one of everyday, moderate, high, very-high")
            config.tiers[tier_key] = [Tier(provider, model)]
        mode = _normalize_mode(args.mode) if args.mode else None
        tier_key = mode.replace("-", "_") if mode else ""
        if tier_key in TIERS:
            mode = tier_key.replace("_", "-") + "-only"
        mode = mode or config.default_mode
        _refresh_catalogs()
        app = ProxyApp(config)
        # Pinned sessions only require the selected tier; automatic routing follows startup policy.
        with redirect_stdout(sys.stderr):
            pinned_tier = app.router.tier_for_mode(mode)
            if pinned_tier is not None:
                entry = app.gateway.tier_status()[pinned_tier]
                if not entry["ok"]:
                    if entry["candidates"]:
                        first = entry["candidates"][0]["provider"]
                        raise NoSubscriptionAuth(
                            f"{pinned_tier}: no usable candidate; "
                            f"run `monti login {first}`")
                    raise NoSubscriptionAuth(
                        f"{pinned_tier}: no candidates configured; "
                        "run `monti setup` or add one to config.yaml")
            else:
                app.check_auth()
        preset = getattr(args, "permission_preset", None)
        sandbox_flag = getattr(args, "sandbox", None)
        add_dirs = [Path(p).expanduser().resolve() for p in (getattr(args, "add_dir", None) or [])]
        plan_flag = bool(getattr(args, "plan", False))
        agent = TerminalAgent(
            app, workspace, mode=mode, yes=args.yes, max_steps=args.max_steps,
            permission_preset=preset,
            sandbox=sandbox_flag,
            add_dirs=add_dirs,
            plan_mode=plan_flag,
        )
        resume_id = getattr(args, "resume", None)
        cont = bool(getattr(args, "continue_session", False))
        if cont or resume_id is not None:
            note = agent.resume_session(None if (cont or resume_id == "__LATEST__") else resume_id)
            print(note, file=sys.stderr)
        prompt = " ".join(args.prompt)
        if not sys.stdin.isatty():
            piped = sys.stdin.read().strip()
            prompt = "\n\n".join(part for part in (prompt, piped) if part)
            if not prompt:
                raise ValueError("provide a task as an argument or on stdin")
        if prompt:
            try:
                agent.turn(prompt)
                return 0
            finally:
                agent.close()
        from .tui import run_tui, should_use_tui
        plain = bool(getattr(args, "plain", False))
        if should_use_tui(plain=plain, has_prompt=False):
            try:
                return run_tui(agent, app)
            finally:
                agent.close()
        return agent.run()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except (RouterError, HttpStatusError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def cmd_setup(args) -> int:
    from .onboarding import run_setup

    try:
        return run_setup(_store(), output=Path(args.out) if args.out else None,
                         open_browser=not args.no_browser)
    except (RouterError, HttpStatusError, OSError, ValueError) as exc:
        print(f"setup failed: {exc}", file=sys.stderr)
        return 1


def cmd_doctor(args) -> int:
    from .doctor import run_doctor

    return run_doctor(
        _config_path(args.config),
        _store(),
        probe=bool(args.probe),
        check_catalogs=not bool(args.no_catalog),
    )


def cmd_opencode(args) -> int:
    from . import VIRTUAL_MODELS

    try:
        config = load_config(args.config)
    except (ValueError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    port = args.port or config.port
    labels = {
        "router-auto": "Router · auto",
        "router-everyday": "Router · everyday",
        "router-moderate": "Router · moderate",
        "router-high": "Router · high",
        "router-very-high": "Router · very high",
    }
    snippet = {
        "provider": {
            "model-router": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": f"http://127.0.0.1:{port}/v1"},
                "models": {
                    model_id: {"name": labels.get(model_id, model_id)}
                    for model_id in VIRTUAL_MODELS
                },
            }
        }
    }
    print(json.dumps(snippet, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="monti",
                                     description="Terminal coding assistant with subscription model routing",
                                     epilog="Run monti with no arguments for a session, or monti \"your task\".")
    parser.add_argument("-V", "--version", action="version", version=f"monti {__version__}")
    # Existing model-router commands remain available.
    sub = parser.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="interactive subscription login")
    login.add_argument("provider", choices=sorted(REGISTRY))
    login.add_argument("--no-browser", action="store_true",
                       help="print the URL instead of opening a browser")
    login.set_defaults(func=cmd_login)
    logout = sub.add_parser("logout", help="delete stored subscription tokens")
    logout.add_argument("provider", choices=sorted(REGISTRY))
    logout.set_defaults(func=cmd_logout)
    status = sub.add_parser("status", help="show stored subscription logins")
    status.set_defaults(func=cmd_status)
    trust = sub.add_parser("trust", help="approve or revoke workspace hooks and MCP configuration")
    trust.add_argument("--workspace", default=".", help="workspace directory (default: current directory)")
    trust.add_argument("--revoke", action="store_true", help="revoke approval for this workspace")
    trust.set_defaults(func=cmd_trust)
    serve_p = sub.add_parser("serve", help="run the OpenAI-compatible proxy")
    serve_p.add_argument("--config", default=None, help="path to config.yaml")
    serve_p.add_argument("--port", type=int, default=None, help="listen port")
    serve_p.set_defaults(func=cmd_serve)
    models = sub.add_parser("models", help="show configured models and availability")
    models.add_argument("--config")
    models.add_argument("--all", action="store_true",
                        help="list every model in each provider's live catalog")
    models.set_defaults(func=cmd_models)
    stats = sub.add_parser("stats", help="summarize routing, wallet, and classifier logs")
    stats.add_argument("--config", default=None, help="path to config.yaml")
    stats.add_argument("--log-dir", default=None, help="override log directory")
    stats.add_argument("--last", type=int, default=None, help="summarize only the last N entries")
    stats.set_defaults(func=cmd_stats)
    evaluate = sub.add_parser("eval", help="score classification or run verifier-checked live tasks")
    evaluate.add_argument("--dataset", default="evaluations/tasks.json", help="evaluation JSON dataset")
    evaluate.add_argument("--config", default=None, help="path to config.yaml")
    evaluate.add_argument("--limit", type=int, default=None, help="use only the first N tasks")
    evaluate.add_argument("--mode", action="append",
                          choices=("auto", "everyday-only", "moderate-only", "high-only",
                                   "very-high-only", "weak-first-escalate"),
                          help="live routing mode; repeat for comparisons (default: auto)")
    evaluate.add_argument("--execute", action="store_true",
                          help="run tasks with verifier checks using live subscriptions")
    evaluate.add_argument("--max-steps", type=int, default=20, help="maximum model calls per live task")
    evaluate.add_argument("--output", default=None, help="write full metrics and results as JSON")
    evaluate.add_argument("--show-errors", action="store_true", help="list misclassified task ids")
    evaluate.add_argument("--min-accuracy", type=float, default=0.0,
                          help="fail unless heuristic accuracy meets this 0..1 threshold")
    evaluate.set_defaults(func=cmd_eval)
    setup = sub.add_parser("setup", help="connect subscriptions, auto-pick models, save config")
    setup.add_argument("--out", default=None, help="write config here instead of the user config")
    setup.add_argument("--no-browser", action="store_true",
                       help="print login URLs instead of opening a browser")
    setup.set_defaults(func=cmd_setup)
    doctor = sub.add_parser("doctor", help="audit config, token permissions, catalogs, and chat health")
    doctor.add_argument("--config", default=None, help="path to config.yaml")
    doctor.add_argument("--probe", action="store_true",
                        help="send a tiny live chat ping to each ready provider")
    doctor.add_argument("--no-catalog", action="store_true",
                        help="skip live catalog lookups")
    doctor.set_defaults(func=cmd_doctor)
    opencode = sub.add_parser("opencode", help="print opencode provider config JSON for the active port")
    opencode.add_argument("--config", default=None, help="path to config.yaml")
    opencode.add_argument("--port", type=int, default=None, help="override proxy port")
    opencode.set_defaults(func=cmd_opencode)
    chat = sub.add_parser("chat", help="interactive session or one-shot coding task")
    chat.add_argument("prompt", nargs="*", help="task; omit for an interactive session")
    chat.add_argument("--config", help="path to config.yaml")
    chat.add_argument("--workspace", default=".", help="workspace directory (default: current directory)")
    chat.add_argument("--mode", choices=("auto", "everyday", "moderate", "high", "very-high",
                                         "everyday-only", "moderate-only", "high-only",
                                         "very-high-only", "weak-first-escalate"))
    chat.add_argument("--model", help="override a tier with provider/model")
    chat.add_argument("--tier", choices=("everyday", "moderate", "high", "very-high"),
                      default="moderate", help="tier to override with --model")
    chat.add_argument("--yes", "-y", action="store_true",
                      help="turbo permissions: allow tools without prompts (deny rules still apply)")
    chat.add_argument("--permission-preset",
                      choices=("default", "request_review", "turbo"),
                      default=None,
                      help="agy-style permission preset (default: from permissions.yaml or 'default')")
    sandbox = chat.add_mutually_exclusive_group()
    sandbox.add_argument("--sandbox", dest="sandbox", action="store_true", default=None,
                         help="force terminal sandbox on when bubblewrap is available")
    sandbox.add_argument("--no-sandbox", dest="sandbox", action="store_false",
                         help="disable terminal sandbox")
    chat.add_argument("--add-dir", action="append", default=[],
                      help="grant read/write access to an extra directory (repeatable)")
    chat.add_argument("--max-steps", type=int, default=50, help="maximum model calls per task")
    chat.add_argument("-c", "--continue", dest="continue_session", action="store_true",
                      help="continue the most recent session for this workspace")
    chat.add_argument("--resume", nargs="?", const="__LATEST__", default=None,
                      help="resume a saved session by id/prefix (or latest when omitted)")
    chat.add_argument("--plan", action="store_true",
                      help="start in read-only Plan mode (toggle with Shift+Tab in TUI)")
    chat.add_argument("--plain", action="store_true",
                      help="classic line-based REPL instead of the interactive TUI")
    chat.set_defaults(func=cmd_chat)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = {"login", "logout", "status", "trust", "serve", "models", "stats", "eval",
                "chat", "setup", "doctor", "opencode"}
    if not argv or (argv[0] not in commands and argv[0] not in ("-h", "--help", "-V", "--version")):
        argv.insert(0, "chat")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
