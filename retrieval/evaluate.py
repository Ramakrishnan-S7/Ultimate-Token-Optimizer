"""Offline retrieval evaluation for task-to-tool JSON files."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from retrieval.tool_index import BM25Index
from retrieval.tool_specs import load_tool_specs


def evaluate(
    tasks: list[dict],
    tool_records: list[dict],
    k: int = 5,
) -> dict[str, float | int]:
    specs = load_tool_specs(tool_records)
    index = BM25Index(specs)
    top1_hits = 0
    topk_hits = 0

    valid_tasks = [
        task
        for task in tasks
        if isinstance(task, dict)
        and isinstance(task.get("task"), str)
        and isinstance(task.get("expected_tool"), str)
    ]
    for task in valid_tasks:
        results = index.find_tools(task["task"], k=k)
        names = [spec.name for spec in results]
        if names and names[0] == task["expected_tool"]:
            top1_hits += 1
        if task["expected_tool"] in names:
            topk_hits += 1

    task_count = len(valid_tasks)
    top1_rate = top1_hits / task_count if task_count else 0.0
    topk_rate = topk_hits / task_count if task_count else 0.0
    return {
        "task_count": task_count,
        "top1_hits": top1_hits,
        "topk_hits": topk_hits,
        "top1_hit_rate": top1_rate,
        "topk_hit_rate": topk_rate,
    }


def _read_json(path: str) -> list:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, list):
        raise ValueError("JSON input must be a list")
    return value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", required=True, help="Task JSON list")
    parser.add_argument("--tools", required=True, help="Tool-record JSON list")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()

    report = evaluate(
        _read_json(args.tasks),
        _read_json(args.tools),
        k=args.k,
    )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
