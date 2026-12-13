# Changelog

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
