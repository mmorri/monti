"""Agent Skills: layered discovery, load_skill tool, CLI, and git tools."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from model_router.classifier import Classifier
from model_router.cli import main
from model_router.config import RouterConfig, Tier
from model_router.instructions import (
    discover_skills,
    format_skills_prompt,
    load_skill_content,
)
from model_router.permissions import PermissionConfig, PermissionEngine
from model_router.router import Router
from model_router.sessions import SessionStore
from model_router.tools import WorkspaceTools


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MODEL_ROUTER_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home, cfg


def _write_skill(root: Path, name: str, body: str = "Do the thing.",
                 description: str = "Demo skill", extra: str = "") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n# {name}\n\n{body}\n",
        encoding="utf-8")
    return skill_dir


def test_layered_discovery_precedence(tmp_path: Path, isolated_home):
    home, cfg = isolated_home
    ws = tmp_path / "repo"
    ws.mkdir()
    # Same skill name in three roots: workspace .agents wins over Monti
    # global config, which wins over the personal ~/.claude location.
    _write_skill(ws / ".agents" / "skills", "shared", body="workspace version")
    _write_skill(cfg / "skills", "shared", body="global monti version")
    _write_skill(home / ".claude" / "skills", "shared", body="claude version")
    _write_skill(home / ".claude" / "skills", "claude-only", body="only in claude dir")
    _write_skill(home / ".agents" / "skills", "agents-home", body="home agents")

    skills = {s.name: s for s in discover_skills(ws)}
    assert set(skills) == {"shared", "claude-only", "agents-home"}
    assert "workspace version" in skills["shared"].path.read_text(encoding="utf-8")
    assert skills["shared"].source == ".agents/skills"
    assert skills["claude-only"].source == "~/.claude/skills"


def test_folded_frontmatter_description(tmp_path: Path, isolated_home):
    ws = tmp_path / "repo"
    ws.mkdir()
    skill_dir = ws / ".monti" / "skills" / "folded"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: folded\ndescription: >\n  First line of the description\n"
        "  continues here.\n---\nBody.\n", encoding="utf-8")
    skills = discover_skills(ws)
    assert skills[0].description == "First line of the description continues here."


def test_manual_only_detection(tmp_path: Path, isolated_home):
    _home, _cfg = isolated_home
    ws = tmp_path / "repo"
    ws.mkdir()
    _write_skill(ws / ".monti" / "skills", "quiet",
                 extra="disable-model-invocation: true\n")
    codex_dir = _write_skill(ws / ".agents" / "skills", "codex-skill")
    (codex_dir / "agents").mkdir()
    (codex_dir / "agents" / "openai.yaml").write_text(
        "policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
    _write_skill(ws / ".agents" / "skills", "normal")

    skills = {s.name: s for s in discover_skills(ws)}
    assert skills["quiet"].manual_only is True
    assert skills["codex-skill"].manual_only is True
    assert skills["normal"].manual_only is False
    prompt = format_skills_prompt(list(skills.values()))
    assert "manual only" in prompt


def test_load_skill_content_and_tool(tmp_path: Path, isolated_home):
    ws = tmp_path / "repo"
    ws.mkdir()
    skill_dir = _write_skill(
        ws / ".monti" / "skills", "demo", body="Follow these steps.",
        extra="allowed-tools: Bash(git:*) Read\n")
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "guide.md").write_text("ref", encoding="utf-8")

    content = load_skill_content(ws, "demo")
    assert "Follow these steps." in content
    assert "references/guide.md" in content
    assert "allowed-tools" in content
    assert str(skill_dir) in content

    with pytest.raises(ValueError, match="unknown skill"):
        load_skill_content(ws, "nope")

    tools = WorkspaceTools(ws, lambda *a, **k: True)
    result = tools.execute("load_skill", json.dumps({"name": "demo"}))
    assert "Follow these steps." in result
    # Plan mode keeps read-only tools available, load_skill included.
    tools.plan_mode = True
    names = [t["function"]["name"] for t in tools.all_tool_schemas()]
    assert "load_skill" in names and "write_file" not in names
    assert "steps" in tools.execute("load_skill", json.dumps({"name": "demo"}))


def test_agent_skill_commands(tmp_path: Path, isolated_home):
    from model_router.agent import TerminalAgent

    ws = tmp_path / "repo"
    ws.mkdir()
    _write_skill(ws / ".agents" / "skills", "demo", body="Be careful.")
    cfg = RouterConfig()
    cfg.tiers = {
        "everyday": [Tier("zai", "glm-5.3-flash")],
        "moderate": [Tier("kimi", "kimi-for-coding")],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    gw = SimpleNamespace(
        tier_status=lambda: {t: {"ok": True, "candidates": [
            {"provider": c.provider, "model": c.model, "ok": True, "transport": "ok"}
            for c in cands]} for t, cands in cfg.tiers.items()},
        cooling=lambda _p: False,
    )
    app = SimpleNamespace(
        config=cfg, gateway=gw,
        router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _r: None)),
        requests=SimpleNamespace(append=lambda *_a, **_k: None),
        available=lambda _p: True, store=SimpleNamespace(), catalogs={},
        effort="medium")
    agent = TerminalAgent(
        app, ws, output=io.StringIO(), diagnostic=io.StringIO(), yes=True,
        permissions=PermissionEngine(
            PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
        session_store=SessionStore(tmp_path / "sessions"),
        persist_sessions=False)

    assert "demo" in agent.skills_summary()
    prompt = agent.skill_turn_prompt("demo", "fix the parser")
    assert "load_skill" in prompt and "fix the parser" in prompt
    with pytest.raises(ValueError, match="Unknown skill"):
        agent.skill_turn_prompt("nope", "x")


def test_cli_skills_lifecycle(tmp_path: Path, isolated_home, capsys):
    _home, cfg = isolated_home
    ws = tmp_path / "repo"
    ws.mkdir()

    # new (global by default)
    assert main(["skills", "new", "demo", "--description", "Demo skill"]) == 0
    created = cfg / "skills" / "demo" / "SKILL.md"
    assert created.is_file()
    assert "name: demo" in created.read_text(encoding="utf-8")
    # duplicate new fails
    assert main(["skills", "new", "demo"]) == 1

    # list (text + json) sees it via the user skills root
    assert main(["skills", "list", "--workspace", str(ws)]) == 0
    assert "demo" in capsys.readouterr().out
    assert main(["skills", "list", "--workspace", str(ws), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [s["name"] for s in listed] == ["demo"]

    # show prints loaded content
    assert main(["skills", "show", "demo", "--workspace", str(ws)]) == 0
    assert "demo" in capsys.readouterr().out

    # add from a local collection dir (copies bundled files), then skip w/o force
    source = tmp_path / "collection" / "myskill"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(
        "---\nname: myskill\ndescription: Added skill\n---\nBody.\n", encoding="utf-8")
    (source / "notes.md").write_text("bundled", encoding="utf-8")
    assert main(["skills", "add", str(tmp_path / "collection")]) == 0
    assert (cfg / "skills" / "myskill" / "notes.md").is_file()
    assert main(["skills", "add", str(tmp_path / "collection")]) == 1

    # remove Monti-owned; external skills are refused
    assert main(["skills", "remove", "myskill"]) == 0
    assert not (cfg / "skills" / "myskill").exists()
    external = _write_skill(_home / ".claude" / "skills", "external")
    # remove only deletes Monti-owned installs; external skills are refused
    assert main(["skills", "remove", "external"]) == 1
    assert external.is_dir()


def test_cli_skills_add_from_git_bare_repo(tmp_path: Path, isolated_home):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    _home, cfg = isolated_home
    repo = tmp_path / "skillrepo"
    repo.mkdir()
    _write_skill(repo / "skills" / "fromgit", "fromgit", body="Cloned body.")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    full_env = {**__import__("os").environ, **env}
    subprocess.run(["git", "init", "-q"], cwd=repo, env=full_env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, env=full_env, check=True)
    subprocess.run(["git", "commit", "-qm", "skill"], cwd=repo, env=full_env, check=True)
    bare = tmp_path / "skillrepo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)],
                   env=full_env, check=True)

    assert main(["skills", "add", str(bare), "--path", "skills"]) == 0
    assert (cfg / "skills" / "fromgit" / "SKILL.md").is_file()


def test_git_tools(tmp_path: Path):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    ws = tmp_path / "repo"
    ws.mkdir()
    env = {**__import__("os").environ, "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q"], cwd=ws, env=env, check=True)
    (ws / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=ws, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, env=env, check=True)
    (ws / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    (ws / "new.txt").write_text("untracked\n", encoding="utf-8")

    tools = WorkspaceTools(ws, lambda *a, **k: True)
    status = tools.execute("git_status", "{}")
    assert "a.txt" in status and "new.txt" in status
    diff = tools.execute("git_diff", "{}")
    assert "+two" in diff
    staged = tools.execute("git_diff", json.dumps({"staged": True}))
    assert "+two" not in staged

    subprocess.run(["git", "add", "-A"], cwd=ws, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "second"], cwd=ws, env=env, check=True)
    log = tools.execute("git_log", json.dumps({"limit": 1}))
    assert "second" in log and "init" not in log
    shown = tools.execute("git_show", json.dumps({"rev": "HEAD", "path": "a.txt"}))
    assert "second" in shown and "+two" in shown
    rejected = tools.execute("git_show", json.dumps({"rev": "--upload-pack=evil"}))
    assert rejected.startswith("Error:")
    assert "upload-pack" not in rejected
    ranged = tools.execute("git_show", json.dumps({"rev": "HEAD~1..HEAD"}))
    assert ranged.startswith("Error:")
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET\n", encoding="utf-8")
    escaped = tools.execute("git_log", json.dumps({"path": str(outside)}))
    assert escaped.startswith("Error:")
    assert "SECRET" not in escaped
    protected = tools.execute("git_show", json.dumps({"rev": "HEAD", "path": ".git/config"}))
    assert "protected" in protected


def test_update_tasks_merge_and_invariants(tmp_path: Path):
    ws = tmp_path / "repo"
    ws.mkdir()
    tools = WorkspaceTools(ws, lambda *a, **k: True)
    tools.plan_mode = True
    names = {t["function"]["name"] for t in tools.all_tool_schemas()}
    assert "git_log" in names and "update_tasks" in names
    assert "write_file" not in names

    first = tools.execute("update_tasks", json.dumps({
        "tasks": [
            {"id": "log", "content": "Add git log", "status": "completed"},
            {"id": "show", "content": "  Add   git show  ", "status": "pending"},
        ],
    }))
    assert "[x] log: Add git log" in first
    assert "[ ] show: Add git show" in first
    assert tools.tasks[1]["content"] == "Add git show"

    both = tools.execute("update_tasks", json.dumps({
        "merge": True,
        "tasks": [
            {"id": "show", "content": "Add git show", "status": "in_progress"},
            {"id": "rail", "content": "Show tasks on the rail", "status": "in_progress"},
        ],
    }))
    assert both.startswith("Error:")
    assert [t["status"] for t in tools.tasks] == ["completed", "pending"]

    merged = tools.execute("update_tasks", json.dumps({
        "merge": True,
        "tasks": [
            {"id": "show", "content": "Add git show", "status": "in_progress"},
            {"id": "rail", "content": "Show tasks on the rail", "status": "pending"},
        ],
    }))
    assert "[>] show: Add git show" in merged
    assert "[ ] rail: Show tasks on the rail" in merged
    assert merged.endswith("2 open, 3 total")

    cleared = tools.execute("update_tasks", json.dumps({"tasks": []}))
    assert cleared == "(no tasks)"
    assert tools.tasks == []


def test_tasks_resume_into_system_prompt(tmp_path: Path, isolated_home):
    from model_router.agent import TerminalAgent

    ws = tmp_path / "repo"
    ws.mkdir()
    cfg = RouterConfig()
    cfg.tiers = {
        "everyday": [Tier("zai", "glm-5.3-flash")],
        "moderate": [Tier("kimi", "kimi-for-coding")],
        "high": [Tier("openai", "gpt-6-sol")],
        "very_high": [Tier("anthropic", "claude-opus-5-5")],
    }
    gw = SimpleNamespace(
        tier_status=lambda: {t: {"ok": True, "candidates": [
            {"provider": c.provider, "model": c.model, "ok": True, "transport": "ok"}
            for c in cands]} for t, cands in cfg.tiers.items()},
        cooling=lambda _p: False,
    )
    store = SessionStore(tmp_path / "sessions")

    def _agent() -> TerminalAgent:
        app = SimpleNamespace(
            config=cfg, gateway=gw,
            router=Router(cfg, Classifier(model_fn=None, log_fn=lambda _r: None)),
            requests=SimpleNamespace(append=lambda *_a, **_k: None),
            available=lambda _p: True, store=SimpleNamespace(), catalogs={},
            effort="medium")
        return TerminalAgent(
            app, ws, output=io.StringIO(), diagnostic=io.StringIO(), yes=True,
            permissions=PermissionEngine(
                PermissionConfig(preset="turbo"), workspace=ws, sandbox_available=False),
            session_store=store)

    agent = _agent()
    agent.messages.append({"role": "user", "content": "track the work"})
    agent.tools.execute("update_tasks", json.dumps({
        "tasks": [{"id": "show", "content": "Add git show", "status": "in_progress"}],
    }))
    agent._save_session_best_effort()

    resumed = _agent()
    note = resumed.resume_session(agent.session)
    assert note.startswith("Resumed session")
    assert resumed.tools.tasks == [
        {"id": "show", "content": "Add git show", "status": "in_progress"}]
    assert "Current tasks:" in resumed.messages[0]["content"]
    assert "Add git show" in resumed.messages[0]["content"]
    resumed.clear()
    assert resumed.tools.tasks == []
    assert "Current tasks:" not in resumed.messages[0]["content"]
