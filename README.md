# Monti

**A difficulty-based model router for coding agents, powered only by the
subscriptions you already pay for.** Every request is classified (trivial /
easy / medium / hard) and routed to one of four tiers — everyday, moderate,
high, very_high — each an ordered pool of interchangeable candidates across
your Kimi, Anthropic, Meta Muse, Windsurf, OpenAI, and Z.ai subscriptions.
Same model on two subscriptions? List it twice: the router burns the wallet
you prefer and rotates when one cools down. OAuth login only.
**No API keys anywhere**: not stored, not accepted, not even as a fallback.
Fail closed, always.

Monti is a standalone local service, not a plugin or a fork. It works with
[opencode](https://opencode.ai) (first-class, via a 10-line config) and any
OpenAI-compatible client — and it ships its own terminal session UI for
quick tasks (Textual TUI; `monti --plain` for the classic REPL).

## What it does

- **Orchestrates cheap + fast**: Cursor-Router-style — local heuristic
  first (default **easy** → everyday), flash model only when the turn is
  ambiguous/long. Classifier pool: GLM Coding Plan flash → Muse contributor
  → kimi highspeed; latest user turn only, max_tokens=16, 1s timeout.
- **Rotates wallets**: each tier is a pool of provider/model candidates in
  your preference order. A 429/quota refusal cools that wallet down for
  `cooldown_seconds` (default 300s) and the next wallet serves — same
  quality band, different subscription. Only then does the request climb
  to the next rung up. A dead grant (`RELOGIN_REQUIRED`) skips the whole
  wallet, never fails the tier.
- **Escalates sessions** (`weak-first-escalate`): start at the routed tier,
  climb one rung after repeated tool errors or an explicit "this isn't working".
- **Lists live model catalogs** per logged-in subscription, so pinning a model
  never means guessing IDs.
- **Keeps tokens safe**: `~/.config/model-router/<provider>/auth.json`,
  mode 0600, atomic writes, per-provider refresh locks, one-retry-on-401 then
  a clear `RELOGIN_REQUIRED:<provider>`.
- **Terminal session UI**: interactive `monti` uses a Textual TUI — Grok-style
  color blocks for chat / tool output / clipboard paste, OpenCode-style right
  column for mode, wallet, tiers, and recent tools. Use `monti --plain` (or
  `NO_COLOR`) for the classic line REPL.

## Provider support

| Provider | Login | Chat |
|---|---|---|
| `kimi` (kimi.ai, CN kimi.com optional) | device flow | ✅ |
| `anthropic` (Claude Pro/Max) | PKCE browser | ✅ |
| `muse` (Meta Muse Code) | device flow + key mint | ✅ |
| `windsurf` (Cognition) | browser OAuth | ✅ Connect-RPC |
| `openai` (ChatGPT/Codex) | PKCE browser | ✅ Responses API |
| `zai` (GLM Coding Plan) | plan key¹ | ✅ |
| `copilot` (GitHub Copilot) | device flow | ✅ |
| `xai` (Grok) | PKCE browser | ✅ |
| `cursor` | PKCE browser | chat not ported — fails closed (see [docs/TRANSPORTS.md](docs/TRANSPORTS.md)) |

¹ Narrow, documented exception: providers whose plans expose no portable
OAuth flow (currently Z.ai) accept the plan key interactively via
`monti login zai` only — never config or environment. See SPEC.md.

## Quickstart

Requires **Python 3.11+** on **macOS or Linux**.

**As a CLI tool** (recommended — no clone, no activation):

```sh
uv tool install git+https://github.com/mmorri/monti   # or: pipx install git+https://github.com/mmorri/monti
monti setup           # connect subscriptions → auto-picks models → saves config
monti doctor          # verify config, token permissions, and live catalogs (--probe for live ping)
monti models          # live catalogs + pool status (--all for full catalogs)
monti                 # interactive TUI session (/help; monti --plain for classic REPL)
```

In chat/TUI: `/models` lists every coding family from your logged-in
subscriptions (wallet-agnostic); `/effort low|medium|high|max` sets the
effort level (default **medium**, shown on the right rail).
Catalogs refresh automatically (6h TTL under `~/.config/model-router/catalogs.json`).

`monti setup` walks you through each provider login (skip what you don't
have), probes the live catalog of everything connected, and builds the
tier pools + free-first classifier from what actually exists on your
accounts — saving to `~/.config/model-router/config.yaml`, fully
hand-editable afterwards.

**From a checkout** (for development):

```sh
git clone https://github.com/mmorri/monti && cd monti
uv venv && uv pip install -e .      # or: python3 -m venv .venv && .venv/bin/pip install -e .
source .venv/bin/activate           # <- without this, `monti` is not on PATH
monti login kimi
```

## Configuration

Monti looks for `config.yaml` in the **current directory first**, then in
`~/.config/model-router/config.yaml` — so a one-time setup works from any
directory:

```sh
mkdir -p ~/.config/model-router
cp config.yaml ~/.config/model-router/config.yaml   # from a checkout
$EDITOR ~/.config/model-router/config.yaml          # pin your tiers
monti serve                                         # uses it anywhere
```

Each tier holds an ordered pool of `{provider, model}` candidates;
`monti models` (or `monti models --all`) lists every logged-in provider's
live catalog so you never guess a model ID. Without any config file Monti
uses built-in defaults (kimi fast lanes, muse high, anthropic top).

## Use with opencode

```sh
monti serve          # or: model-router serve --config <path>
monti opencode       # prints the opencode JSON block below for your active port
```

```json
{
  "provider": {
    "model-router": {
      "npm": "@ai-sdk/openai-compatible",
      "options": { "baseURL": "http://127.0.0.1:8787/v1" },
      "models": {
        "router-auto":      { "name": "Router · auto" },
        "router-everyday":  { "name": "Router · everyday" },
        "router-moderate":  { "name": "Router · moderate" },
        "router-high":      { "name": "Router · high" },
        "router-very-high": { "name": "Router · very high" }
      }
    }
  }
}
```

Pick a router model in opencode's model picker, or send an
`X-Router-Mode: auto|everyday-only|moderate-only|high-only|very-high-only|weak-first-escalate`
header from any client. Responses include `X-Router-Tier`, `X-Router-Provider`,
`X-Router-Model`, and `X-Router-Verdict` headers; `GET /health` reports live
tier readiness.

## Modes

- `auto` (default): classify each request; trivial/easy→everyday,
  medium→moderate, hard→very_high (cheap by default; step up when needed).
- `everyday-only` / `moderate-only` / `high-only` / `very-high-only`: pin the tier.
- `weak-first-escalate`: start at the routed tier; climb one rung after N
  consecutive tool errors or an explicit signal ("this isn't working", …).
  Sessions are tracked via the `X-Router-Session` header.

## Security model

- Subscription OAuth tokens are the only credentials, stored mode 0600 and
  never logged; errors are status-only (no token material in URLs or bodies).
- Config containing anything key-shaped is rejected at load time, and a
  source-scan test fails the build on key-shaped strings or env reads.
- `monti serve` binds `127.0.0.1` only without proxy authentication
  (single-user trusted-host model: any local process on the machine can reach
  the localhost proxy).
- Permissions follow an Antigravity (`agy`)-style model: `action(target)` rules
  with Deny > Ask > Allow, presets `default` / `request_review` / `turbo`
  (`--yes`), optional `~/.config/model-router/permissions.yaml`, and
  `--add-dir` for extra folders. Monti's own config/token store root is always
  denied to agent file tools, even under `turbo` / `--yes` / `--add-dir`.
  Under `default`, workspace reads/writes are free and shell runs in a
  network-isolated bubblewrap sandbox when `bwrap` is available; internet
  (`fetch_url`) and host/network shell ask first. Approvals support
  allow-once / allow-session / deny (`/permissions`, `/allow`).

## Logs

- `~/.config/model-router/logs/requests.jsonl` — per call: verdict, tier,
  model, latency, tokens, fallback, errors.
- `~/.config/model-router/logs/classifications.jsonl` — every verdict.
- `monti stats` (optionally `--last N`) summarizes request volume, rotations,
  escalations, avg/p95 latency, token totals, and classifier hit rates.

## Tests

```sh
uv run python -m pytest tests/ -q
```

## Documentation

- [SPEC.md](SPEC.md) — design spec, including the plan-key exception.
- [docs/TRANSPORTS.md](docs/TRANSPORTS.md) — per-provider transport status
  and the Cursor decision record.
- [THIRD_PARTY.md](THIRD_PARTY.md) — attributions for the MIT-licensed OAuth
  flows this project ports.

## Disclaimer

Monti authenticates with your personal subscriptions the same way the
providers' own CLI clients do. Some providers' terms of service may not
contemplate third-party clients using subscription tokens; you are responsible
for how you use your own accounts. Provider gateways change without notice —
when they do, transports here fail closed with clear errors instead of
silently degrading. This project is not affiliated with or endorsed by any
provider.
