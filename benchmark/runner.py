
import argparse
import asyncio
import json
import statistics
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import gateway.server as gateway

from codemode.runner import Limits
from router.adaptive import AdaptiveRouter
from trimming.metrics import count_tokens
from trimming.trimmer import trim_result

from benchmark.normalizers import normalize_result


BASE_DIR = Path(__file__).resolve().parent
TASKS_FILE = BASE_DIR / "tasks.json"
RESULTS_DIR = BASE_DIR / "results"

MODES = ("baseline", "trim", "code", "optimizer")


def now():
    return datetime.now(timezone.utc).isoformat()


def json_size(value):
    return count_tokens(value)


def token_method():
    try:
        import tiktoken
        return "tiktoken"
    except ImportError:
        return "byte_estimate"


def matches(expected, actual):
    """Compare expected fields recursively against actual output."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False

        return all(
            key in actual and matches(value, actual[key])
            for key, value in expected.items()
        )

    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False

        if len(expected) != len(actual):
            return False

        return all(
            matches(exp, got)
            for exp, got in zip(expected, actual)
        )

    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if not isinstance(actual, (int, float)):
            return False

        return abs(expected - actual) <= 0.000001

    return expected == actual


def normalize(task, raw):
    return normalize_result(
        task["server_id"],
        task["tool_name"],
        raw,
        task.get("expected", {}),
        task.get("arguments", {})
    )


def code_script(task):
    """
    Execute the MCP tool through the real Deno sandbox.

    The current gateway CODE implementation makes one tool call.
    Normalization and correctness checking happen after sandbox execution.
    """
    server_tool = (
        task["server_id"] + "__" + task["tool_name"]
    )

    arguments = json.dumps(
        task.get("arguments", {}),
        ensure_ascii=False
    )

    tool_name = json.dumps(server_tool)

    return (
        f"const raw = await tools.call({tool_name}, {arguments});\n"
        "return raw;"
    )


async def execute_baseline(task):
    start = perf_counter()

    raw = await gateway.pool.call_tool(
        task["server_id"],
        task["tool_name"],
        task.get("arguments", {})
    )

    latency = (perf_counter() - start) * 1000

    return {
        "raw": raw,
        "returned": raw,
        "latency_ms": latency,
        "tool_calls": 1,
        "fallback": False,
        "route": "direct",
        "execution_details": {}
    }


async def execute_trim(task):
    start = perf_counter()

    raw = await gateway.pool.call_tool(
        task["server_id"],
        task["tool_name"],
        task.get("arguments", {})
    )

    trimmed = trim_result(
        f"{task['server_id']}__{task['tool_name']}",
        raw if isinstance(raw, dict) else {"result": raw},
        task["task_id"]
    )

    latency = (perf_counter() - start) * 1000

    return {
        "raw": raw,
        "returned": trimmed.data,
        "latency_ms": latency,
        "tool_calls": 1,
        "fallback": False,
        "route": "trim",
        "execution_details": {
            "result_id": trimmed.result_id,
            "trimmed": trimmed.trimmed,
            "removed": trimmed.removed
        }
    }


async def execute_code(task):
    start = perf_counter()

    bridge = gateway._make_sandbox_bridge(
        task["task_id"],
        "low",
        False
    )

    outcome = await gateway.runner.run_code(
        code_script(task),
        limits=Limits(
            timeout_s=30,
            memory_mb=128,
            max_tool_calls=5,
            max_output_bytes=64000
        ),
        bridge=bridge,
        context={
            "task_id": task["task_id"],
            "server_id": task["server_id"],
            "tool_name": task["tool_name"]
        }
    )

    latency = (perf_counter() - start) * 1000

    if not outcome.ok:
        raise RuntimeError(
            f"CODE failed ({outcome.error_type}): {outcome.error}"
        )

    raw = outcome.result

    return {
        "raw": raw,
        "returned": raw,
        "latency_ms": latency,
        "tool_calls": len(outcome.tool_calls),
        "fallback": False,
        "route": "code",
        "execution_details": {
            "sandbox_latency_ms": outcome.latency_ms,
            "stdout": outcome.stdout,
            "error_type": outcome.error_type
        }
    }


async def execute_optimizer(task):
    start = perf_counter()

    # Prevent cached results from being counted as fresh executions.
    gateway.router._cache.clear()

    routing = await gateway.router.route(
        task_id=task["task_id"],
        description=(
            f"Benchmark task: {task['category']} "
            f"operation in {task['domain']}"
        ),
        server_id=task["server_id"],
        tool_name=task["tool_name"],
        arguments=task.get("arguments", {}),
        risk_level="low"
    )

    raw = routing["result"]

    trimmed = trim_result(
        f"{task['server_id']}__{task['tool_name']}",
        raw if isinstance(raw, dict) else {"result": raw},
        task["task_id"]
    )

    latency = (perf_counter() - start) * 1000

    execution_mode = routing.get("execution_mode", "direct")

    return {
        "raw": raw,
        "returned": trimmed.data,
        "latency_ms": latency,
        "tool_calls": 0 if execution_mode == "cache" else 1,
        "fallback": bool(routing.get("fallback_from")),
        "route": execution_mode,
        "execution_details": {
            "mode": routing.get("mode"),
            "route_reason": routing.get("route_reason"),
            "fallback_from": routing.get("fallback_from"),
            "code_error": routing.get("code_error"),
            "trimmed": trimmed.trimmed,
            "removed": trimmed.removed
        }
    }


EXECUTORS = {
    "baseline": execute_baseline,
    "trim": execute_trim,
    "code": execute_code,
    "optimizer": execute_optimizer
}


async def run_one(task, mode, run_id):
    record = {
        "run_id": run_id,
        "task_id": task["task_id"],
        "mode": mode,
        "domain": task["domain"],
        "timestamp": now(),
        "success": False,
        "correct": False,
        "error": None,
        "raw_tokens": 0,
        "returned_tokens": 0,
        "tokens_saved": 0,
        "reduction_percent": 0.0,
        "latency_ms": 0.0,
        "tool_calls": 0,
        "fallback": False,
        "route": None,
        "token_count_method": token_method(),
        "execution_details": {}
    }

    try:
        result = await EXECUTORS[mode](task)

        raw = result["raw"]
        returned = result["returned"]

        raw_tokens = json_size(raw)
        returned_tokens = json_size(returned)

        normalized = normalize(task, returned)

        correct = matches(
            task.get("expected", {}),
            normalized
        )

        saved = max(0, raw_tokens - returned_tokens)

        record.update({
            "success": True,
            "correct": correct,
            "raw_tokens": raw_tokens,
            "returned_tokens": returned_tokens,
            "tokens_saved": saved,
            "reduction_percent": (
                round(saved / raw_tokens * 100, 2)
                if raw_tokens else 0.0
            ),
            "latency_ms": round(result["latency_ms"], 3),
            "tool_calls": result["tool_calls"],
            "fallback": result["fallback"],
            "route": result["route"],
            "execution_details": result["execution_details"]
        })

    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"

    return record


def save_results(records, run_id):
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    jsonl_path = RESULTS_DIR / f"{run_id}.jsonl"
    summary_path = RESULTS_DIR / f"{run_id}_summary.json"

    with jsonl_path.open("w", encoding="utf-8") as file:
        for record in records:
            file.write(
                json.dumps(record, ensure_ascii=False) + "\n"
            )

    summary = {
        "run_id": run_id,
        "timestamp": now(),
        "total_records": len(records),
        "modes": {}
    }

    for mode in MODES:
        rows = [r for r in records if r["mode"] == mode]
        successful = [r for r in rows if r["success"]]
        correct = [r for r in rows if r["correct"]]

        summary["modes"][mode] = {
            "tasks": len(rows),
            "successful": len(successful),
            "correct": len(correct),
            "success_rate": round(
                len(successful) / len(rows) * 100, 2
            ) if rows else 0,
            "accuracy": round(
                len(correct) / len(rows) * 100, 2
            ) if rows else 0,
            "average_latency_ms": round(
                statistics.mean(
                    r["latency_ms"] for r in successful
                ), 3
            ) if successful else 0,
            "average_raw_tokens": round(
                statistics.mean(
                    r["raw_tokens"] for r in successful
                ), 2
            ) if successful else 0,
            "average_returned_tokens": round(
                statistics.mean(
                    r["returned_tokens"] for r in successful
                ), 2
            ) if successful else 0,
            "average_reduction_percent": round(
                statistics.mean(
                    r["reduction_percent"] for r in successful
                ), 2
            ) if successful else 0,
            "total_tool_calls": sum(
                r["tool_calls"] for r in rows
            ),
            "fallbacks": sum(
                1 for r in rows if r["fallback"]
            )
        }

    with summary_path.open("w", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)

    return jsonl_path, summary_path, summary


async def main():
    parser = argparse.ArgumentParser(
        description="Ultimate Token Optimizer benchmark runner"
    )

    parser.add_argument(
        "--task",
        help="Run one task ID instead of the full dataset"
    )

    parser.add_argument(
        "--mode",
        choices=MODES,
        help="Run only one benchmark mode"
    )

    args = parser.parse_args()

    with TASKS_FILE.open(encoding="utf-8") as file:
        dataset = json.load(file)

    tasks = dataset["tasks"]

    if args.task:
        tasks = [
            task for task in tasks
            if task["task_id"] == args.task
        ]

        if not tasks:
            raise ValueError(f"Task not found: {args.task}")

    modes = [args.mode] if args.mode else list(MODES)

    run_id = str(uuid.uuid4())
    records = []

    print(f"Run ID: {run_id}")
    print(f"Tasks: {len(tasks)}")
    print(f"Modes: {', '.join(modes)}")

    # Use the existing gateway lifespan to initialize its isolated pool,
    # policy, Deno runner and adaptive router.
    async with gateway.lifespan(gateway.app):
        for task in tasks:
            for mode in modes:
                record = await run_one(task, mode, run_id)
                records.append(record)

                status = (
                    "PASS" if record["success"] and record["correct"]
                    else "FAIL"
                )

                print(
                    f"{status} | {task['task_id']} | {mode} | "
                    f"{record['latency_ms']:.2f} ms | "
                    f"{record['raw_tokens']} -> "
                    f"{record['returned_tokens']} tokens"
                )

    jsonl_path, summary_path, summary = save_results(
        records,
        run_id
    )

    print("\n=== BENCHMARK SUMMARY ===")

    for mode, values in summary["modes"].items():
        print(
            f"{mode:10} | "
            f"Accuracy: {values['accuracy']:6.2f}% | "
            f"Latency: {values['average_latency_ms']:8.2f} ms | "
            f"Reduction: {values['average_reduction_percent']:6.2f}%"
        )

    print("\nResults:", jsonl_path)
    print("Summary:", summary_path)


if __name__ == "__main__":
    asyncio.run(main())
