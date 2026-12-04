from pathlib import Path
import json

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

app = FastAPI(title="Ultimate Token Optimizer")

BASE = Path("/app/dashboard")
RESULTS = Path("/app/benchmark/results")


@app.get("/")
def landing():
    return FileResponse(BASE / "landing.html")


@app.get("/dashboard")
@app.get("/dashboard/")
def dashboard():
    return FileResponse(BASE / "index.html")


@app.get("/api/runs")
def get_runs():
    runs = []
    if not RESULTS.exists():
        return {"runs": []}

    for path in RESULTS.glob("*_summary.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["run_id"] = path.name.replace("_summary.json", "")
            runs.append(data)
        except (OSError, json.JSONDecodeError):
            continue

    runs.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return {"runs": runs}


@app.get("/api/run/{run_id}")
def get_run(run_id: str):
    if not run_id.replace("-", "").isalnum():
        raise HTTPException(400, "Invalid run ID")

    summary_path = RESULTS / f"{run_id}_summary.json"
    records_path = RESULTS / f"{run_id}.jsonl"

    if not summary_path.exists():
        raise HTTPException(404, "Benchmark run not found")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    records = []

    if records_path.exists():
        for line in records_path.read_text(encoding="utf-8").splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    return {"summary": summary, "records": records}


@app.get("/health")
def health():
    return {"status": "ok"}