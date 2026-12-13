from __future__ import annotations

import json
from pathlib import Path

import pytest

from model_router.cli import main
from model_router.evaluation import EvaluationTask, classification_report, load_tasks


def test_committed_dataset_and_offline_report():
    tasks = load_tasks(Path("evaluations/tasks.json"))
    assert len(tasks) == 50
    assert sum(bool(task.check) for task in tasks) == 8
    assert len({task.difficulty for task in tasks}) == 4

    report = classification_report(tasks)
    assert report["total"] == 50
    assert 0 <= report["accuracy"] <= 1
    assert sum(
        count for row in report["confusion"].values() for count in row.values()
    ) == 50


def test_dataset_validation_rejects_unsafe_paths():
    with pytest.raises(ValueError, match="unsafe workspace file path"):
        EvaluationTask.from_dict({
            "id": "unsafe",
            "prompt": "write outside",
            "difficulty": "easy",
            "files": {"../outside.txt": "no"},
        })


def test_eval_cli_offline_writes_json(tmp_path: Path, capsys):
    output = tmp_path / "report.json"
    assert main([
        "eval",
        "--dataset", "evaluations/tasks.json",
        "--limit", "5",
        "--output", str(output),
    ]) == 0
    assert "Heuristic classifier:" in capsys.readouterr().out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["classification"]["total"] == 5
    assert "live" not in report
