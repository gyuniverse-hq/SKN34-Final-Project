"""Import and read aggregate results from archived skin model evaluations."""

import hashlib
import json

import httpx

from app.clients.mlflow_client import publish_run, skin_evaluation_runs
from app.schemas.admin import SkinEvaluation, SkinEvaluationHistory, SkinEvaluationResult

EXPERIMENT = "skin-analysis"


def publish_evaluation(uri: str, model: SkinEvaluation) -> str:
    params = {"model_version": model.version, "source_report": model.report}
    metrics = {}
    for row in model.results:
        for key in ("target", "dataset", "checkpoint_sha256"):
            params[f"{row.task}.{key}"] = getattr(row, key)
        for key in ("samples", "accuracy", "macro_f1"):
            metrics[f"{row.task}.{key}"] = getattr(row, key)
    content = json.dumps(model.model_dump(), sort_keys=True).encode()
    return publish_run(
        uri,
        EXPERIMENT,
        model.version,
        tags={"skin.stage": "archived-evaluation"},
        params=params,
        metrics=metrics,
        artifacts=[],
        archive_sha256=hashlib.sha256(content).hexdigest(),
    )


def _read_model(run: dict) -> SkinEvaluation:
    params = {p["key"]: p["value"] for p in run["data"]["params"]}
    metrics = {m["key"]: m["value"] for m in run["data"]["metrics"]}
    rows = []
    for key in sorted(params):
        if key.endswith(".target"):
            task = key.removesuffix(".target")
            rows.append(
                SkinEvaluationResult(
                    task=task,
                    target=params[key],
                    dataset=params[f"{task}.dataset"],
                    checkpoint_sha256=params[f"{task}.checkpoint_sha256"],
                    samples=metrics[f"{task}.samples"],
                    accuracy=metrics[f"{task}.accuracy"],
                    macro_f1=metrics[f"{task}.macro_f1"],
                )
            )
    return SkinEvaluation(
        version=params["model_version"], report=params["source_report"], results=rows
    )


async def evaluation_history(uri: str | None) -> SkinEvaluationHistory:
    if not uri:
        return SkinEvaluationHistory(status="unconfigured")
    try:
        models = {}
        for run in await skin_evaluation_runs(uri, EXPERIMENT):
            model = _read_model(run)
            models.setdefault(model.version, model)
        return SkinEvaluationHistory(status="ready", models=list(models.values()))
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError):
        return SkinEvaluationHistory(status="unavailable")
