# Changelog

## Unreleased

### Added

- Read-only `git_log` and `git_show` tools so the agent can inspect commit
  history and a single patch without a shell approval. Revisions are a
  commit-ish (`HEAD`, `HEAD~1`, a branch, or a sha); paths must stay inside
  the workspace.
- Session task list: `update_tasks` keeps at most one item in progress, `/tasks`
  prints the checklist, the right rail shows what's still open, and the list
  is saved and restored with the session.

## 0.4.0 — 2026-12-13

### Added

- Quota-aware wallet routing: within a tier the least-burned subscription now
  serves first (observed tokens/requests, seeded from the recent request log
  across restarts), for both the proxy and the terminal agent. Explicit
  wallet/model preference still outranks burn order.
- Subscription quota visibility: the TUI right rail shows the active wallet's
  provider-reported rate-limit windows (captured from response headers, e.g.
  Anthropic unified 5h/7d utilization + reset countdowns) alongside locally
  observed burn; the same data is in `GET /health`, `monti models`, and
  `/wallet`.
- Cross-harness Agent Skills: discovery from `.monti/skills`, `.agents/skills`
  (walking to the repo root), `.claude/skills`, `.codex/skills`,
  `.cursor/skills`, `.opencode/skills`, `.gemini/skills`, `.github/skills`,
  and the matching global roots; a `load_skill` tool; `/skills` and
  `/skill <name> <task>`; and `monti skills list/show/add/new/remove`
  (local paths and git URLs). See `docs/SKILLS.md`.
- Read-only `git_status` / `git_diff` tools.
- Tag-triggered release workflow (`.github/workflows/release.yml`) that
  verifies the tag matches the package version, runs the test suite, builds
  distributions with SHA-256 sums, and publishes the GitHub release.

### Fixed

- Classifier wallet timeout now actually bounds routing: the collector runs
  on a daemon thread, so a hung wallet raises at the 1s cap instead of
  stalling until it finishes on its own.
- Difficulty heuristic: word-boundary keyword matching (no more
  "formatting" → trivial), severity precedence hard > medium > trivial, and
  broader trivial/medium patterns. The offline evaluation set grew from 50
  to 70 tasks and the heuristic now scores 70/70.

### Changed

- Request/classification logs rotate by size (10 MiB × 3 backups; `monti
  stats` reads rotated segments) and saved sessions are pruned to the newest
  200.
- The proxy rejects request bodies over 16 MiB with `413` before reading
  them.
- CI enforces a coverage floor (`fail_under = 65`, ratcheting up from the
  70% recorded at v0.3.0) instead of only reporting it.

## 0.3.0 — 2026-12-13

### Added

- Persistent sessions, resumable conversations, context metering, pruning, and
  automatic or manual compaction.
- Read-only Plan mode, structured user questions, prompt history, multiline
  composing, and workspace-file completion in the terminal UI.
- Per-turn checkpoints and `/undo` for Monti-managed file edits, including
  cancelled and failed turns.
- Hierarchical `AGENTS.md` / `CLAUDE.md`, skills, custom slash commands, and
  pre/post tool hooks.
- Stdio and HTTP MCP tools with permission rules and lifecycle management.
- Anthropic prompt caching for multi-turn tool conversations.
- Explicit workspace automation approval through `monti trust` or `/trust`.
- Development dependency group, coverage, Ruff, and cross-platform CI.
- Local routing evaluation tooling for comparing automatic and pinned routing.

### Changed

- MCP reads now time out, cancellation is cooperative, and failed startup
  closes partially initialized processes.
- Undo uses stable turn anchors across compaction, bounded snapshots, atomic
  restoration, and conflict detection for later external edits.
- The installed client version is reported consistently as 0.3.0.

### Security

- Repository-provided hooks and MCP servers no longer execute automatically.
  Approval is tied to the exact configuration digest and must be renewed after
  either file changes. Turbo/`--yes` does not bypass this boundary.

## 0.2.0 — 2026-12-04

- Terminal UI, permission presets and sandboxing, live provider catalogs,
  effort controls, subscription setup, provider health checks, and the initial
  GitHub Pages site.
