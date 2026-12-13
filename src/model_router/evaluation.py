"""Offline classifier scoring and opt-in, verifier-checked agent evaluations."""

from __future__ import annotations

import copy
import io
import json
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .classifier import heuristic_classify
from .config import MODES, RouterConfig

VERDICTS = ("trivial", "easy", "medium", "hard")


@dataclass(frozen=True)
class EvaluationTask:
    task_id: str
    prompt: str
    difficulty: str
    files: dict[str, str] = field(default_factory=dict)
    check: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "EvaluationTask":
        if not isinstance(raw, dict):
            raise ValueError("each evaluation task must be an object")
        task_id = str(raw.get("id") or "").strip()
        prompt = str(raw.get("prompt") or "").strip()
        difficulty = str(raw.get("difficulty") or "").strip().lower()
        if not task_id or not prompt:
            raise ValueError("evaluation tasks require nonempty id and prompt")
        if difficulty not in VERDICTS:
            raise ValueError(f"{task_id}: difficulty must be one of {VERDICTS}")
        raw_files = raw.get("files") or {}
        if not isinstance(raw_files, dict):
            raise ValueError(f"{task_id}: files must be an object")
        files: dict[str, str] = {}
        for name, content in raw_files.items():
            path = PurePosixPath(str(name))
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ValueError(f"{task_id}: unsafe workspace file path: {name}")
            files[path.as_posix()] = str(content)
        return cls(
            task_id=task_id,
            prompt=prompt,
            difficulty=difficulty,
            files=files,
            check=str(raw.get("check") or "").strip(),
        )


def load_tasks(path: Path) -> list[EvaluationTask]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load evaluation dataset {path}: {exc}") from None
    entries = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise ValueError("evaluation dataset must contain a nonempty tasks list")
    tasks = [EvaluationTask.from_dict(entry) for entry in entries]
    ids = [task.task_id for task in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("evaluation task ids must be unique")
    return tasks


def classification_report(tasks: list[EvaluationTask]) -> dict:
    results = []
    confusion = {
        expected: {actual: 0 for actual in VERDICTS}
        for expected in VERDICTS
    }
    for task in tasks:
        actual = heuristic_classify(task.prompt)
        confusion[task.difficulty][actual] += 1
        results.append({
            "id": task.task_id,
            "expected": task.difficulty,
            "actual": actual,
            "ok": actual == task.difficulty,
        })
    correct = sum(result["ok"] for result in results)
    return {
        "total": len(tasks),
        "correct": correct,
        "accuracy": correct / len(tasks) if tasks else 0.0,
        "confusion": confusion,
        "results": results,
    }


def _p95(values: list[int]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return float(ordered[max(0, (len(ordered) * 95 + 99) // 100 - 1)])


def _execute_one(config: RouterConfig, task: EvaluationTask, mode: str, max_steps: int) -> dict:
    from .agent import TerminalAgent
    from .proxy import ProxyApp

    started = time.monotonic()
    completed = False
    error = ""
    routes: list[dict] = []
    tokens = 0
    check_returncode: int | None = None
    with tempfile.TemporaryDirectory(prefix="monti-eval-") as tmp:
        workspace = Path(tmp)
        for name, content in task.files.items():
            target = workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        agent = TerminalAgent(
            ProxyApp(copy.deepcopy(config)),
            workspace,
            mode=mode,
            max_steps=max_steps,
            input_fn=lambda _prompt: "n",
            output=io.StringIO(),
            diagnostic=io.StringIO(),
            persist_sessions=False,
            permission_preset="default",
            sandbox=True,
        )
        try:
            agent.turn(task.prompt)
            completed = True
        except Exception as exc:  # noqa: BLE001 — record each failed benchmark case
            error = f"{type(exc).__name__}: {exc}"
        finally:
            routes = list(agent._turn_routes)
            tokens = sum(agent._wallet_tokens.values())
            agent.close()
        if completed:
            try:
                checked = subprocess.run(
                    ["/bin/sh", "-c", task.check],
                    cwd=workspace,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=60,
                    check=False,
                )
                check_returncode = checked.returncode
            except (OSError, subprocess.TimeoutExpired) as exc:
                error = f"verifier: {exc}"
    return {
        "id": task.task_id,
        "mode": mode,
        "success": completed and check_returncode == 0,
        "completed": completed,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "tokens": tokens,
        "routes": routes,
        "rotations": max(0, len({route["provider"] for route in routes}) - 1),
        "escalated": any(route.get("escalated") for route in routes),
        "check_returncode": check_returncode,
        "error": error,
    }


def execute_tasks(
    config: RouterConfig,
    tasks: list[EvaluationTask],
    *,
    modes: list[str],
    max_steps: int,
) -> dict:
    invalid = [mode for mode in modes if mode not in MODES]
    if invalid:
        raise ValueError(f"invalid evaluation modes: {', '.join(invalid)}")
    executable = [task for task in tasks if task.check]
    results = [
        _execute_one(config, task, mode, max_steps)
        for mode in modes
        for task in executable
    ]
    summaries = {}
    for mode in modes:
        rows = [result for result in results if result["mode"] == mode]
        latencies = [result["latency_ms"] for result in rows]
        successes = sum(result["success"] for result in rows)
        summaries[mode] = {
            "total": len(rows),
            "successes": successes,
            "success_rate": successes / len(rows) if rows else 0.0,
            "average_latency_ms": statistics.mean(latencies) if latencies else 0.0,
            "p95_latency_ms": _p95(latencies),
            "tokens": sum(result["tokens"] for result in rows),
            "rotations": sum(result["rotations"] for result in rows),
            "escalations": sum(result["escalated"] for result in rows),
        }
    return {"tasks": len(executable), "summary": summaries, "results": results}


def write_results(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

