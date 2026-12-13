"""Agy-style permission engine and sandbox tests."""

from __future__ import annotations

import json

import pytest

from model_router.permissions import (
    PermissionConfig,
    PermissionEngine,
    format_rule,
    load_permissions,
    parse_rule,
)
from model_router.sandbox import bwrap_available, run_sandboxed
from model_router.tools import WorkspaceTools


def test_parse_and_format_rule():
    rule = parse_rule("command(git)")
    assert rule.action == "command" and rule.target == "git"
    assert format_rule("read_url", "pypi.org") == "read_url(pypi.org)"
    mcp_rule = parse_rule("mcp(server:tool)")
    assert mcp_rule.action == "mcp" and mcp_rule.target == "server:tool"
    with pytest.raises(ValueError):
        parse_rule("not-a-rule")
    with pytest.raises(ValueError):
        parse_rule("bogus_action(server)")


def test_precedence_deny_over_ask_over_allow(tmp_path):
    cfg = PermissionConfig(
        preset="turbo",
        allow=[parse_rule("command(git)")],
        ask=[parse_rule("command(*)")],
        deny=[parse_rule("command(sudo)")],
    )
    engine = PermissionEngine(cfg, workspace=tmp_path, sandbox_available=True)
    assert engine.decide("command", "sudo rm -rf /") == "deny"
    assert engine.decide("command", "git status") == "ask"  # ask(*) beats allow(git)
    assert engine.decide("read_url", "example.com") == "allow"  # turbo fallback


def test_path_and_domain_and_command_match(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    engine = PermissionEngine(PermissionConfig(preset="default"),
                              workspace=root, sandbox_available=True)
    assert engine.decide("read_file", (root / "a.py").as_posix()) == "allow"
    assert engine.decide("write_file", (root / "a.py").as_posix()) == "allow"
    outside = tmp_path / "other.txt"
    assert engine.decide("read_file", outside.as_posix()) == "ask"
    assert engine.decide("read_url", "pypi.org") == "ask"
    engine.grant_session("read_url", "pypi.org")
    assert engine.decide("read_url", "files.pypi.org") == "allow"
    assert engine.decide("command", "pwd") == "allow"  # sandboxed default
    assert engine.decide_unsandboxed_command("pwd") == "ask"


def test_write_implies_read_and_deny_read_blocks_write(tmp_path):
    cfg = PermissionConfig(
        preset="request_review",
        allow=[parse_rule(f"write_file({tmp_path / 'shared'})")],
        deny=[parse_rule(f"read_file({tmp_path / 'secret'})")],
    )
    engine = PermissionEngine(cfg, workspace=tmp_path / "ws", sandbox_available=False)
    (tmp_path / "ws").mkdir()
    assert engine.decide("read_file", (tmp_path / "shared" / "x").as_posix()) == "allow"
    assert engine.decide("write_file", (tmp_path / "secret" / "x").as_posix()) == "deny"


def test_dangerous_command_requires_exact_allow(tmp_path):
    cfg = PermissionConfig(
        preset="turbo",
        allow=[parse_rule("command(git)")],
    )
    engine = PermissionEngine(cfg, workspace=tmp_path, sandbox_available=True)
    # Substitution disables prefix match → falls through to turbo allow... wait,
    # turbo returns allow when no explicit match. Use request_review.
    cfg.preset = "request_review"
    engine = PermissionEngine(cfg, workspace=tmp_path, sandbox_available=True)
    assert engine.decide("command", "git status") == "allow"
    assert engine.decide("command", "git log $(whoami)") == "ask"


def test_load_permissions_yaml(tmp_path, monkeypatch):
    path = tmp_path / "permissions.yaml"
    path.write_text(
        "preset: request_review\n"
        "allow:\n  - command(git)\n"
        "deny:\n  - read_file(~/.ssh)\n",
        encoding="utf-8",
    )
    cfg = load_permissions(path)
    assert cfg.preset == "request_review"
    assert cfg.allow[0].target == "git"


def test_tools_session_grant_and_fetch_denied(tmp_path):
    engine = PermissionEngine(
        PermissionConfig(preset="request_review"),
        workspace=tmp_path, sandbox_available=False)
    tools = WorkspaceTools(tmp_path, lambda *_a, **_k: False, permissions=engine)
    assert tools.execute(
        "write_file", json.dumps({"path": "a.txt", "content": "x"})
    ).startswith("Denied by user")
    # Session grant widens to the workspace root (agy-style scope edit).
    tools2 = WorkspaceTools(
        tmp_path,
        lambda *_a, **_k: ("session", str(tmp_path)),
        permissions=engine)
    assert tools2.execute(
        "write_file", json.dumps({"path": "a.txt", "content": "x"})
    ) == "Wrote a.txt"
    # Second write should be allow via session grant without calling approve again.
    tools2.approve = lambda *_a, **_k: False
    assert tools2.execute(
        "write_file", json.dumps({"path": "b.txt", "content": "y"})
    ) == "Wrote b.txt"
    assert tools2.execute(
        "fetch_url", json.dumps({"url": "https://example.com/"})
    ).startswith("Denied by user")


def test_tools_outside_workspace_with_add_dir(tmp_path):
    ws = tmp_path / "ws"
    extra = tmp_path / "extra"
    ws.mkdir()
    extra.mkdir()
    (extra / "note.txt").write_text("hello")
    engine = PermissionEngine(
        PermissionConfig(preset="default"),
        workspace=ws, sandbox_available=bwrap_available())
    engine.add_dir(extra)
    tools = WorkspaceTools(ws, lambda *_a, **_k: False, permissions=engine)
    assert tools.execute(
        "read_file", json.dumps({"path": str(extra / "note.txt")})
    ) == "hello"
    assert tools.execute(
        "write_file",
        json.dumps({"path": str(extra / "out.txt"), "content": "ok"}),
    ) == f"Wrote {(extra / 'out.txt').as_posix()}"


@pytest.mark.skipif(not bwrap_available(), reason="bubblewrap not installed")
def test_sandbox_blocks_network_allows_workspace_write(tmp_path):
    (tmp_path / "marker").write_text("in")
    code, out = run_sandboxed(
        "echo hi > ok.txt; python -c \"import urllib.request; "
        "urllib.request.urlopen('https://example.com', timeout=2)\"",
        cwd=tmp_path,
        write_roots=[tmp_path],
    )
    assert (tmp_path / "ok.txt").read_text().strip() == "hi"
    # Network must fail inside unshare-net (nonzero or error text).
    assert code != 0 or "Error" in out or "error" in out.lower() or "fail" in out.lower()


def test_default_workspace_write_skips_prompt(tmp_path):
    engine = PermissionEngine(
        PermissionConfig(preset="default"),
        workspace=tmp_path, sandbox_available=True)
    called = []

    def approve(msg, **kwargs):
        called.append(msg)
        return False

    tools = WorkspaceTools(tmp_path, approve, permissions=engine)
    assert tools.execute(
        "write_file", json.dumps({"path": "x.txt", "content": "z"})
    ) == "Wrote x.txt"
    assert called == []


def test_token_store_root_always_denied_even_under_turbo_and_add_dir(
        tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    default_store = fake_home / ".config" / "model-router"
    (default_store / "zai").mkdir(parents=True)
    default_auth = default_store / "zai" / "auth.json"
    default_auth.write_text('{"access": "super-secret-default"}\n', encoding="utf-8")
    default_catalog = default_store / "catalogs.json"
    default_catalog.write_text('{"providers": {}}\n', encoding="utf-8")

    custom_store = tmp_path / "custom-store"
    (custom_store / "zai").mkdir(parents=True)
    custom_auth = custom_store / "zai" / "auth.json"
    custom_auth.write_text('{"access": "super-secret-custom"}\n', encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("MODEL_ROUTER_CONFIG_DIR", str(custom_store))

    ws = tmp_path / "ws"
    ws.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "ok.txt").write_text("allowed", encoding="utf-8")

    # Symlinks inside the workspace pointing to the secret file and store root.
    (ws / "auth_link").symlink_to(custom_auth)
    (ws / "store_link").symlink_to(default_store)

    cfg = PermissionConfig(
        preset="turbo",
        allow=[parse_rule("read_file(*)"), parse_rule("write_file(*)")],
    )
    engine = PermissionEngine(cfg, workspace=ws, sandbox_available=False)
    engine.add_dir(default_store)
    engine.add_dir(fake_home / ".config")
    engine.add_dir(custom_store)
    engine.add_dir(extra)

    for protected in (
        default_auth.as_posix(),
        default_catalog.as_posix(),
        "~/.config/model-router/zai/auth.json",
        custom_auth.as_posix(),
        (ws / "auth_link").as_posix(),
        (ws / "store_link" / "zai" / "auth.json").as_posix(),
    ):
        assert engine.decide("read_file", protected) == "deny"
        assert engine.decide("write_file", protected) == "deny"

    tools = WorkspaceTools(ws, lambda *_a, **_k: True, permissions=engine)
    for target in (
        default_auth.as_posix(),
        default_catalog.as_posix(),
        custom_auth.as_posix(),
        "auth_link",
        "store_link/zai/auth.json",
    ):
        read_res = tools.execute("read_file", json.dumps({"path": target}))
        assert read_res.startswith("Error:")
        assert "super-secret" not in read_res
        write_res = tools.execute(
            "write_file", json.dumps({"path": target, "content": "pwned"}))
        assert write_res.startswith("Error:")

    edit_res = tools.execute(
        "edit_file",
        json.dumps({"path": custom_auth.as_posix(), "old": "custom", "new": "x"}))
    assert edit_res.startswith("Error:")
    assert "super-secret-default" in default_auth.read_text(encoding="utf-8")
    assert "super-secret-custom" in custom_auth.read_text(encoding="utf-8")

    # Writing a brand-new file through a symlinked store directory is also blocked.
    new_via_link = tools.execute(
        "write_file",
        json.dumps({"path": "store_link/new.json", "content": "nope"}))
    assert new_via_link.startswith("Error:")
    assert not (default_store / "new.json").exists()

    # Normal extra directory remains accessible under turbo + --add-dir.
    assert tools.execute(
        "read_file", json.dumps({"path": (extra / "ok.txt").as_posix()})
    ) == "allowed"
