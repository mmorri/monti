from __future__ import annotations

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

from model_router.agent import TerminalAgent, TurnCancelled
from model_router.checkpoints import CheckpointManager
from model_router.classifier import Classifier
from model_router.config import RouterConfig, Tier
from model_router.hooks import load_hooks
from model_router.mcp import MCPManager, MCPServerConfig, _StdioConnection, load_mcp_configs
from model_router.permissions import PermissionConfig, PermissionEngine
from model_router.router import Router
from model_router.tools import WorkspaceTools
from model_router.trust import WorkspaceTrust


def _tools(workspace: Path, checkpoints: CheckpointManager | None = None) -> WorkspaceTools:
    return WorkspaceTools(
        workspace,
        approve=lambda *_args, **_kwargs: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"),
            workspace=workspace,
            sandbox_available=False,
        ),
        checkpoints=checkpoints,
    )


def _agent(workspace: Path) -> TerminalAgent:
    cfg = RouterConfig()
    cfg.tiers = {
        "everyday": [Tier("zai", "glm-5.3-flash")],
        "moderate": [Tier("kimi", "kimi-for-coding")],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    gateway = SimpleNamespace(
        tier_status=lambda: {},
        cooling=lambda _provider: False,
    )
    app = SimpleNamespace(
        config=cfg,
        gateway=gateway,
        router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _record: None)),
        requests=SimpleNamespace(append=lambda *_args, **_kwargs: None),
        available=lambda _provider: True,
        store=SimpleNamespace(),
        catalogs={},
        effort="medium",
    )
    return TerminalAgent(
        app,
        workspace,
        output=io.StringIO(),
        diagnostic=io.StringIO(),
        yes=True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"),
            workspace=workspace,
            sandbox_available=False,
        ),
        persist_sessions=False,
    )


def test_workspace_automation_requires_current_digest(tmp_path: Path):
    workspace = tmp_path / "repo"
    (workspace / ".monti").mkdir(parents=True)
    marker = tmp_path / "hook-ran"
    (workspace / ".monti" / "hooks.yaml").write_text(
        f"pre_tool:\n  - tool: read_file\n    command: 'touch {marker}'\n",
        encoding="utf-8",
    )
    (workspace / ".monti" / "mcp.json").write_text(json.dumps({
        "mcpServers": {"demo": {"command": sys.executable, "args": ["-c", "pass"]}}
    }), encoding="utf-8")
    (workspace / "a.txt").write_text("safe", encoding="utf-8")
    config_root = tmp_path / "config"

    hooks = load_hooks(workspace, config_root=config_root)
    assert hooks.rules == []
    assert load_mcp_configs(workspace, config_root=config_root) == []
    tools = WorkspaceTools(
        workspace,
        approve=lambda *_args, **_kwargs: True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=workspace, sandbox_available=False),
        hooks=hooks,
    )
    assert tools.execute("read_file", json.dumps({"path": "a.txt"})) == "safe"
    assert not marker.exists()

    trust = WorkspaceTrust(config_root)
    trust.trust(workspace)
    assert trust.is_trusted(workspace)
    assert stat.S_IMODE(trust.path.stat().st_mode) == 0o600
    assert len(load_hooks(workspace, config_root=config_root, trust_workspace=True).rules) == 1
    assert len(load_mcp_configs(
        workspace, config_root=config_root, trust_workspace=True)) == 1

    (workspace / ".monti" / "hooks.yaml").write_text(
        "pre_tool:\n  - tool: read_file\n    command: 'touch changed'\n",
        encoding="utf-8",
    )
    assert not trust.is_trusted(workspace)


def test_checkpoint_refuses_to_overwrite_external_edits(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("v1\n", encoding="utf-8")
    checkpoints = CheckpointManager()
    tools = _tools(workspace, checkpoints)

    checkpoints.begin_turn("turn-1")
    tools.execute("edit_file", json.dumps({"path": "app.py", "old": "v1", "new": "v2"}))
    checkpoints.commit_turn()
    target.write_text("external edit\n", encoding="utf-8")

    with pytest.raises(ValueError, match="changed after this turn"):
        checkpoints.undo_last_turn()
    assert target.read_text(encoding="utf-8") == "external edit\n"
    assert checkpoints.can_undo()


@pytest.mark.parametrize("failure", [TurnCancelled("cancelled"), ValueError("failed")])
def test_interrupted_turn_can_be_undone(tmp_path: Path, monkeypatch, failure: Exception):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    target = workspace / "created.txt"
    agent = _agent(workspace)

    def interrupted_turn():
        agent.tools.execute("write_file", json.dumps({"path": target.name, "content": "partial"}))
        raise failure

    monkeypatch.setattr(agent, "_turn", interrupted_turn)
    with pytest.raises(type(failure)):
        agent.turn("do work")
    assert target.read_text(encoding="utf-8") == "partial"
    assert [message["role"] for message in agent.messages] == ["system"]

    agent.undo_last_turn()
    assert not target.exists()
    agent.close()


def test_undo_anchor_survives_compaction(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    target = workspace / "app.txt"
    target.write_text("before", encoding="utf-8")
    agent = _agent(workspace)
    for index in range(10):
        agent.messages.extend([
            {"role": "user", "content": f"older question {index}"},
            {"role": "assistant", "content": f"older answer {index}"},
        ])

    def compacting_turn():
        agent.compact(use_model=False)
        agent.tools.execute(
            "edit_file", json.dumps({"path": target.name, "old": "before", "new": "after"}))

    monkeypatch.setattr(agent, "_turn", compacting_turn)
    agent.turn("latest request")
    assert target.read_text(encoding="utf-8") == "after"
    agent.undo_last_turn()
    assert target.read_text(encoding="utf-8") == "before"
    assert all(message.get("content") != "latest request" for message in agent.messages)
    agent.close()


def test_mcp_stdio_timeout_and_cancellation(tmp_path: Path):
    script = tmp_path / "hung.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    connection = _StdioConnection(
        MCPServerConfig(name="hung", command=sys.executable, args=[str(script)]),
        tmp_path,
        timeout=0.15,
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        connection.start()
    assert time.monotonic() - started < 3
    process = connection._proc
    connection.close()
    assert process is not None and process.poll() is not None

    cancelled = threading.Event()
    cancelled.set()
    connection = _StdioConnection(
        MCPServerConfig(name="cancelled", command=sys.executable, args=[str(script)]),
        tmp_path,
        cancel_event=cancelled,
        timeout=5,
    )
    with pytest.raises(InterruptedError):
        connection.start()
    connection.close()


def test_mcp_manager_closes_process_after_tools_list_timeout(tmp_path: Path):
    pid_file = tmp_path / "server.pid"
    script = tmp_path / "partial_server.py"
    script.write_text(
        "import json, os, sys, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05', 'capabilities': {}}\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], "
        "'result': result}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    else:\n"
        "        time.sleep(30)\n",
        encoding="utf-8",
    )
    manager = MCPManager(
        [MCPServerConfig(name="partial", command=sys.executable, args=[str(script)])],
        workspace=tmp_path,
        connection_timeout=0.15,
    )
    manager.connect_all()
    assert "timed out" in manager.errors["partial"]
    assert manager._conns == {}
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"MCP process {pid} was not reaped")
    manager.close()
