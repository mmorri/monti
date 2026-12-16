"""Tests for competitive harness features (Sprints 1-3)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from model_router.agent import TerminalAgent
from model_router.checkpoints import CheckpointManager
from model_router.classifier import Classifier
from model_router.config import RouterConfig, Tier
from model_router.context import (
    compact_messages,
    context_window_for,
    estimate_tokens,
    format_context_usage,
    prune_stale_tool_outputs,
)
from model_router.hooks import load_hooks
from model_router.instructions import (
    discover_custom_commands,
    discover_skills,
    format_skills_prompt,
    load_instructions,
    render_custom_command,
)
from model_router.mcp import MCPManager, load_mcp_configs
from model_router.permissions import PermissionConfig, PermissionEngine, parse_rule
from model_router.providers.anthropic import to_messages_payload
from model_router.providers.base import ChatRequest
from model_router.router import Router
from model_router.sessions import SessionStore
from model_router.tools import TOOLS, WorkspaceTools
from model_router.tui.blocks import extract_at_token, format_diff_rich, match_workspace_files


def test_anthropic_prompt_caching_enabled_for_tools_and_multiturn():
    # Minimal tool-less call keeps plain string system prompt.
    plain = to_messages_payload(ChatRequest(
        messages=[{"role": "system", "content": "hi"}, {"role": "user", "content": "yo"}],
        model="claude-sonnet-5-5", stream=False,
    ))
    assert plain["system"] == "hi"

    # Agent call with tools + 4+ messages adds ephemeral cache breakpoints.
    cached = to_messages_payload(ChatRequest(
        messages=[
            {"role": "system", "content": "You are Monti."},
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "ok 1"},
            {"role": "user", "content": "turn 2"},
            {"role": "assistant", "content": "ok 2"},
            {"role": "user", "content": "turn 3"},
        ],
        model="claude-sonnet-5-5",
        tools=TOOLS,
        stream=True,
    ))
    assert isinstance(cached["system"], list)
    assert cached["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert cached["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert cached["messages"][-1]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_context_estimation_pruning_and_compaction():
    assert context_window_for("claude-sonnet-5-5") == 200_000
    assert context_window_for("muse-spark-1.3") == 1_000_000
    assert format_context_usage(14_000, 200_000) == "14k / 200k (7%)"

    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "read big file"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
        ]},
        {"role": "tool", "tool_call_id": "t1", "content": "A" * 10_000},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "next 1"},
        {"role": "assistant", "content": "ans 1"},
        {"role": "user", "content": "next 2"},
        {"role": "assistant", "content": "ans 2"},
        {"role": "user", "content": "latest"},
    ]
    before = estimate_tokens(msgs)
    pruned = prune_stale_tool_outputs(msgs, keep_recent=4, max_chars=800)
    assert pruned == 1
    assert "pruned" in msgs[3]["content"]
    assert estimate_tokens(msgs) < before

    compacted, b_tok, a_tok = compact_messages(
        msgs, summarize_fn=lambda _m: "Goal: tested big file. Remaining: latest.",
        keep_recent=4,
    )
    assert compacted[0]["role"] == "system"
    assert "Goal: tested big file" in compacted[1]["content"]
    assert a_tok <= b_tok
    # Tail must not start with an orphaned tool message.
    assert compacted[3]["role"] != "tool"


def test_session_store_permissions_and_resume(tmp_path: Path):
    sdir = tmp_path / "sessions"
    store = SessionStore(sdir)
    ws = tmp_path / "ws"
    ws.mkdir()

    path = store.save(
        "abcd1234efgh",
        workspace=ws,
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Fix login bug"},
            {"role": "assistant", "content": "Done"},
        ],
        mode="high-only",
        effort="high",
        plan_mode=True,
    )
    assert stat.S_IMODE(os.stat(sdir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    listed = store.list_sessions(workspace=ws)
    assert len(listed) == 1
    assert listed[0].title == "Fix login bug"
    assert listed[0].turns == 1

    # Prefix load works.
    loaded = store.load("abcd1234")
    assert loaded is not None
    assert loaded["effort"] == "high"
    assert loaded["plan_mode"] is True


def test_checkpoints_and_undo_restore_and_delete(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    existing = ws / "app.py"
    existing.write_text("v1\n", encoding="utf-8")

    cp = CheckpointManager()
    tools = WorkspaceTools(
        ws,
        approve=lambda *_a, **_k: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
        checkpoints=cp,
    )

    cp.begin_turn("turn-1")
    tools.execute("edit_file", json.dumps({"path": "app.py", "old": "v1", "new": "v2"}))
    tools.execute("write_file", json.dumps({"path": "new.py", "content": "hello\n"}))
    cp.commit_turn()

    assert existing.read_text() == "v2\n"
    assert (ws / "new.py").is_file()

    checkpoint, restored = cp.undo_last_turn()
    assert checkpoint.turn_id == "turn-1"
    assert existing.read_text() == "v1\n"
    assert not (ws / "new.py").exists()
    assert any("restored app.py" in r for r in restored)
    assert any("removed new.py" in r for r in restored)


def test_plan_mode_blocks_writes_and_shell_and_ask_user_works(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "readme.txt").write_text("hello", encoding="utf-8")

    asked = []
    tools = WorkspaceTools(
        ws,
        approve=lambda *_a, **_k: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
        ask_user_fn=lambda q, opts: asked.append((q, opts)) or opts[0],
    )
    tools.plan_mode = True
    names = {t["function"]["name"] for t in tools.all_tool_schemas()}
    assert "read_file" in names and "ask_user" in names
    assert "write_file" not in names and "edit_file" not in names and "run_shell" not in names

    assert "Plan mode is read-only" in tools.execute(
        "write_file", json.dumps({"path": "x.txt", "content": "nope"}))
    assert not (ws / "x.txt").exists()
    assert tools.execute("read_file", json.dumps({"path": "readme.txt"})) == "hello"

    ans = tools.execute("ask_user", json.dumps({
        "question": "Pick approach?", "options": ["Fast", "Thorough"],
    }))
    assert ans == "User answered: Fast"
    assert asked == [("Pick approach?", ["Fast", "Thorough"])]


def test_cancel_event_aborts_shell_promptly(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cancel = threading.Event()
    tools = WorkspaceTools(
        ws,
        approve=lambda *_a, **_k: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo", sandbox=False),
            workspace=ws, sandbox_available=False),
        cancel_event=cancel,
    )

    def _trigger():
        time.sleep(0.15)
        cancel.set()

    t = threading.Thread(target=_trigger, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        tools.execute("run_shell", json.dumps({"command": "sleep 10"}))
    elapsed = time.monotonic() - started
    assert elapsed < 3.0


def test_instructions_skills_custom_commands_and_hooks(tmp_path: Path, monkeypatch):
    # Skills discovery also reads cross-harness home roots; isolate HOME so
    # the developer's real ~/.claude/skills etc. don't leak into the fixture.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = tmp_path / "cfg"
    ws = tmp_path / "repo" / "sub"
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    ws.mkdir(parents=True)
    (cfg / "skills" / "demo-skill").mkdir(parents=True)
    (ws / ".monti" / "commands").mkdir(parents=True)

    (cfg / "AGENTS.md").write_text("global rule", encoding="utf-8")
    (tmp_path / "repo" / "CLAUDE.md").write_text("repo rule", encoding="utf-8")
    (ws / "AGENTS.md").write_text("sub rule", encoding="utf-8")

    merged = load_instructions(ws, config_root=cfg)
    assert "global rule" in merged and "repo rule" in merged and "sub rule" in merged
    assert merged.index("global rule") < merged.index("repo rule") < merged.index("sub rule")

    (cfg / "skills" / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo helper\n---\n# Body\n",
        encoding="utf-8",
    )
    skills = discover_skills(ws, config_root=cfg)
    assert len(skills) == 1 and skills[0].name == "demo-skill"
    assert "demo-skill" in format_skills_prompt(skills)

    (ws / ".monti" / "commands" / "review.md").write_text(
        "---\ndescription: Code review\n---\nReview $ARGUMENTS carefully.",
        encoding="utf-8",
    )
    cmds = discover_custom_commands(ws, config_root=cfg)
    assert "/review" in cmds
    assert render_custom_command(cmds["/review"], "src/app.py") == "Review src/app.py carefully."

    # Hooks: pre_tool exit 2 blocks, post_tool appends note.
    (ws / ".monti" / "hooks.yaml").write_text(
        "pre_tool:\n"
        "  - tool: write_file\n"
        "    command: 'echo blocked-by-hook; exit 2'\n"
        "post_tool:\n"
        "  - tool: read_file\n"
        "    command: 'echo post-ran'\n",
        encoding="utf-8",
    )
    (ws / "a.txt").write_text("hi", encoding="utf-8")
    hooks = load_hooks(ws, config_root=cfg, trust_workspace=True)
    tools = WorkspaceTools(
        ws,
        approve=lambda *_a, **_k: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
        hooks=hooks,
    )
    blocked = tools.execute("write_file", json.dumps({"path": "b.txt", "content": "x"}))
    assert "blocked-by-hook" in blocked and not (ws / "b.txt").exists()
    read_out = tools.execute("read_file", json.dumps({"path": "a.txt"}))
    assert "hi" in read_out and "post-ran" in read_out


def test_mcp_stdio_client_end_to_end(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / ".monti").mkdir(parents=True)
    server_script = tmp_path / "echo_mcp.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if mid is None:\n"
        "        continue\n"
        "    if method == 'initialize':\n"
        "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}}\n"
        "    elif method == 'tools/list':\n"
        "        res = {'tools': [{'name': 'ping', 'description': 'Echo ping', "
        "'inputSchema': {'type': 'object', 'properties': {'msg': {'type': 'string'}}}}]}\n"
        "    elif method == 'tools/call':\n"
        "        args = (msg.get('params') or {}).get('arguments') or {}\n"
        "        res = {'content': [{'type': 'text', 'text': 'pong:' + str(args.get('msg', ''))}]}\n"
        "    else:\n"
        "        res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    (ws / ".monti" / "mcp.json").write_text(json.dumps({
        "mcpServers": {
            "demo": {"command": sys.executable, "args": [str(server_script)]}
        }
    }), encoding="utf-8")

    configs = load_mcp_configs(ws, config_root=tmp_path / "empty_cfg", trust_workspace=True)
    mgr = MCPManager(configs, workspace=ws)
    try:
        mgr.connect_all()
        assert mgr.has_tool("mcp__demo__ping")
        assert "demo: 1 tool(s)" in mgr.summary()

        # Respects permission deny on mcp(demo:*).
        denied_engine = PermissionEngine(
            PermissionConfig(preset="turbo", deny=[parse_rule("mcp(demo:*)")]),
            workspace=ws, sandbox_available=False,
        )
        t_denied = WorkspaceTools(ws, approve=lambda *_a, **_k: True,
                                  permissions=denied_engine, mcp=mgr)
        out_denied = t_denied.execute("mcp__demo__ping", json.dumps({"msg": "hi"}))
        assert "Blocked by permission deny rule" in out_denied

        # Allowed via turbo preset.
        t_ok = WorkspaceTools(
            ws, approve=lambda *_a, **_k: True,
            permissions=PermissionEngine(
                PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
            mcp=mgr,
        )
        out_ok = t_ok.execute("mcp__demo__ping", json.dumps({"msg": "hello"}))
        assert out_ok == "pong:hello"
    finally:
        mgr.close()


def test_diff_rich_and_at_file_and_tui_harness(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")

    assert extract_at_token("check @src/ma") == (6, "src/ma")
    assert extract_at_token("hello ") is None
    assert "src/main.py" in match_workspace_files(ws, "main")

    rich_diff = format_diff_rich("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new")
    assert "+new" in rich_diff.plain and "-old" in rich_diff.plain

    # Headless TUI checks: @file popup, Shift+Tab plan mode, history, context rail.
    from textual.widgets import OptionList, Static
    from model_router.tui.app import MontiApp
    from model_router.tui.widgets import Composer, TranscriptBlock

    cfg = RouterConfig()
    cfg.tiers = {
        "everyday": [Tier("zai", "glm-5.3-flash")],
        "moderate": [Tier("kimi", "kimi-for-coding")],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    gw = SimpleNamespace(
        tier_status=lambda: {
            t: {"ok": True, "candidates": [
                {"provider": c.provider, "model": c.model, "ok": True, "transport": "ok"}
                for c in cands
            ]} for t, cands in cfg.tiers.items()
        },
        cooling=lambda _p: False,
    )
    app = SimpleNamespace(
        config=cfg, gateway=gw,
        router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _r: None)),
        requests=SimpleNamespace(append=lambda *_a, **_k: None),
        available=lambda _p: True,
        store=SimpleNamespace(),
        catalogs={},
        effort="medium",
    )
    agent = TerminalAgent(
        app, ws, output=io.StringIO(), diagnostic=io.StringIO(), yes=True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
        session_store=SessionStore(tmp_path / "sessions"),
    )

    async def _run():
        tui = MontiApp(agent, app)
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # Context meter rendered on rail.
            ctx_w = tui.query_one("#rail-context", Static)
            assert "/ " in str(ctx_w.render())

            # Task rail starts empty, then follows update_tasks.
            assert "none" in str(tui.query_one("#rail-tasks", Static).render())
            agent.tools.execute("update_tasks", json.dumps({
                "tasks": [{"id": "fix", "content": "Fix cooldown", "status": "in_progress"}],
            }))
            tui._sync_tasks_rail()
            assert "Fix cooldown" in str(tui.query_one("#rail-tasks", Static).render())
            tui._handle_slash("/tasks")
            await pilot.pause()
            shown = [block._text for block in tui.query(TranscriptBlock)]
            assert any("[>] fix: Fix cooldown" in text for text in shown)

            # Quota section rendered on rail (stub gateway reports nothing yet).
            quota_w = tui.query_one("#rail-quota", Static)
            quota_text = str(quota_w.render())
            assert "Z.ai" in quota_text or "—" in quota_text

            # Shift+Tab toggles Plan mode on rail.
            await pilot.press("shift+tab")
            await pilot.pause()
            assert agent.plan_mode is True
            assert "PLAN" in str(tui.query_one("#rail-mode", Static).render())
            await pilot.press("shift+tab")
            await pilot.pause()
            assert agent.plan_mode is False

            # @file autocomplete popup completes workspace file on Tab.
            composer = tui.query_one(Composer)
            menu = tui.query_one("#slash-menu", OptionList)
            for ch in "see @main":
                await pilot.press(ch)
            await pilot.pause()
            assert menu.display and tui._popup_mode == "file"
            await pilot.press("tab")
            await pilot.pause()
            assert composer.value == "see @src/main.py "
            assert not menu.display

            # Multiline Shift+Enter inserts newline; history Up/Down recalls.
            composer.value = ""
            composer.push_history("first prompt")
            composer.push_history("second prompt")
            await pilot.pause()
            await pilot.press("up")
            await pilot.pause()
            assert composer.value == "second prompt"
            await pilot.press("up")
            await pilot.pause()
            assert composer.value == "first prompt"
            await pilot.press("down")
            await pilot.pause()
            assert composer.value == "second prompt"

    asyncio.run(_run())
