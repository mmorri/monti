# Agent Skills in Monti

Monti discovers [Agent Skills](https://agentskills.io/specification) — folders
containing a `SKILL.md` with YAML frontmatter (`name`, `description`) plus
markdown instructions — from its own directories **and** the cross-harness
locations used by Claude Code, Codex, Cursor, opencode, and Gemini CLI. A skill
written for another harness works in Monti unchanged.

Skills are *advertised* to the model by name + description at session start
(cheap: bodies are not inlined). When a skill clearly matches the task the
model calls the built-in `load_skill` tool, which returns the skill body, its
directory, and its bundled files; the model then reads bundled
references/scripts on demand. You can also invoke one explicitly:

- `/skills` — list discovered skills (TUI and `--plain` REPL)
- `/skill <name> <task>` — load that skill, then run the task

## Discovery (precedence order, first definition of a name wins)

Workspace:

1. `.monti/skills/`
2. `.agents/skills/` — walking from the workspace up to the repo root
   (the shared cross-tool location)
3. `.claude/skills/`, `.codex/skills/`, `.cursor/skills/`,
   `.opencode/skills/`, `.gemini/skills/`, `.github/skills/`

Global:

4. `~/.config/model-router/skills/` (or `$MODEL_ROUTER_CONFIG_DIR/skills`)
5. `~/.agents/skills/`, `~/.claude/skills/`, `~/.codex/skills/`,
   `~/.cursor/skills/`, `~/.config/opencode/skills/`, `~/.gemini/skills/`
6. `$CODEX_HOME/skills`, `$CLAUDE_CONFIG_DIR/skills` when those env vars are set

A skill is a directory directly under a skills root containing `SKILL.md`
(one extra category level, `skills/<category>/<skill>/`, is also accepted).
Skill identity is the frontmatter `name`, falling back to the directory name.

## Adding skills

```sh
monti skills new my-skill                 # scaffold ~/.config/model-router/skills/my-skill/SKILL.md
monti skills new my-skill --workspace     # scaffold ./.monti/skills/my-skill/SKILL.md
monti skills add ./path/to/skill-dir      # install a local skill or collection
monti skills add https://github.com/org/skills-repo --path skills
monti skills list [--json]                # what Monti can see, with sources
monti skills show my-skill                # print the loaded instructions
monti skills remove my-skill              # remove a Monti-owned install only
```

Manually: create `<skills-root>/<name>/SKILL.md`:

```markdown
---
name: release-notes
description: Draft release notes from git history. Use when asked to summarize changes for a release.
---

# Release notes

1. Run `git log` …
2. Group changes by …
```

`monti skills add` accepts a single skill directory, a `SKILL.md` file, a
collection directory (every child skill is installed), or a git URL (cloned
shallowly; use `--path` to point inside the repo). Existing installs are
skipped unless `--force`. `monti skills remove` never deletes skills that live
in another harness's directory.

## Frontmatter Monti understands

| Field | Effect |
|---|---|
| `name`, `description` | Identity + when-to-use advertisement (the spec-required pair) |
| `allowed-tools` | Shown to the model as a request from the skill. It is **not** auto-granted — Monti's permission rules still decide whether each call runs |
| `disable-model-invocation: true` | Manual-only: listed as such, invoked via `/skill <name>` |
| `user-invocable: false` | Same manual-only treatment (Claude Code spelling) |
| `agents/openai.yaml` with `allow_implicit_invocation: false` | Same manual-only treatment (Codex spelling) |

## Security notes

A skill is instructions, not code: Monti never executes `SKILL.md` content by
itself, and bundled scripts run only if the model chooses to execute them
through the normal permission-gated tools. Unlike hooks/MCP servers, workspace
skills are not behind the `monti trust` digest gate — they carry the same
trust weight as `AGENTS.md` in the repo (they influence the model, they do not
run). Review skills from untrusted repositories before letting sessions load
them, exactly as you would review their `AGENTS.md`.
