"""Read and publish results on the configured MLflow Tracking server."""

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)


def publish_run(
    uri: str,
    experiment_name: str,
    run_name: str,
    *,
    tags: Mapping[str, str],
    params: Mapping[str, object],
    metrics: Mapping[str, float],
    artifacts: Sequence[Path],
    archive_sha256: str | None = None,
) -> str:
    from mlflow import MlflowClient
    from mlflow.entities import Metric, Param
    from mlflow.environment_variables import MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT
    from mlflow.exceptions import MlflowException

    # Keep the batch command's stdout reserved for its JSON result.
    MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT.set(True)
    client = MlflowClient(tracking_uri=uri)
    experiment = client.get_experiment_by_name(experiment_name)
    if experiment is not None:
        experiment_id = experiment.experiment_id
    else:
        try:
            experiment_id = client.create_experiment(experiment_name)
        except MlflowException as error:
            # Another job may have created the experiment since the lookup.
            if error.error_code != "RESOURCE_ALREADY_EXISTS":
                raise
            experiment = client.get_experiment_by_name(experiment_name)
            if experiment is None:
                raise
            experiment_id = experiment.experiment_id

    if archive_sha256 is not None:
        existing = client.search_runs(
            [experiment_id],
            f"attributes.status = 'FINISHED' AND tags.archive_sha256 = '{archive_sha256}'",
            max_results=1,
        )
        if existing:
            return existing[0].info.run_id
        tags = {**tags, "archive_sha256": archive_sha256}
    run_id = client.create_run(experiment_id, run_name=run_name, tags=tags).info.run_id
    try:
        timestamp = time.time_ns() // 1_000_000
        client.log_batch(
            run_id,
            metrics=[Metric(key, value, timestamp, 0) for key, value in metrics.items()],
            params=[Param(key, str(value)) for key, value in params.items()],
            synchronous=True,
        )
        for artifact in artifacts:
            client.log_artifact(run_id, str(artifact), artifact_path="bundle")
        client.set_terminated(run_id, status="FINISHED")
    except Exception:
        try:
            client.set_terminated(run_id, status="FAILED")
        except Exception as error:
            logger.warning("Could not mark MLflow run %s failed (%s)", run_id, type(error).__name__)
        raise
    return run_id


async def _find_experiment(client: httpx.AsyncClient, name: str) -> str | None:
    response = await client.get(
        "api/2.0/mlflow/experiments/get-by-name", params={"experiment_name": name}
    )
    if (
        response.status_code == 404
        and response.json().get("error_code") == "RESOURCE_DOES_NOT_EXIST"
    ):
        return None
    response.raise_for_status()
    return response.json()["experiment"]["experiment_id"]


async def _search_runs(
    client, experiment_ids, stage, source=None, *, limit=1, page_token=None
) -> tuple[list[dict], str | None]:
    if not experiment_ids:
        return [], None
    conditions = [f"tags.`ar.stage` = '{stage}'", "attributes.status = 'FINISHED'"]
    if source:
        conditions.append(f"tags.`ar.data_source` = '{source}'")
    response = await client.post(
        "api/2.0/mlflow/runs/search",
        json={
            "experiment_ids": experiment_ids,
            "filter": " AND ".join(conditions),
            "order_by": ["attributes.start_time DESC"],
            "max_results": limit,
            **({"page_token": page_token} if page_token else {}),
        },
    )
    response.raise_for_status()
    body = response.json()
    return body.get("runs", []), body.get("next_page_token") or None


async def latest_ar_runs(
    uri: str, experiment_name: str
) -> tuple[dict | None, dict | None, dict | None]:
    async with httpx.AsyncClient(base_url=uri, timeout=3.0, trust_env=False) as client:
        primary_id, smoke_id = await asyncio.gather(
            _find_experiment(client, experiment_name),
            _find_experiment(client, f"{experiment_name}-smoke"),
        )
        primary_ids = [primary_id] if primary_id is not None else []
        synthetic_ids = [value for value in (primary_id, smoke_id) if value is not None]
        (training, _), (synthetic, _), (ab, _) = await asyncio.gather(
            _search_runs(client, primary_ids, "train", "db"),
            _search_runs(client, synthetic_ids, "train", "synthetic"),
            _search_runs(client, primary_ids, "experiment", "db"),
        )
        return (
            training[0] if training else None,
            synthetic[0] if synthetic else None,
            ab[0] if ab else None,
        )


async def ar_run_history(
    uri: str, experiment_name: str, stage: str, page_token: str | None
) -> tuple[list[dict], str | None]:
    async with httpx.AsyncClient(base_url=uri, timeout=3.0, trust_env=False) as client:
        if stage == "train":
            experiments = await asyncio.gather(
                _find_experiment(client, experiment_name),
                _find_experiment(client, f"{experiment_name}-smoke"),
            )
            source = None
        else:
            experiments = [await _find_experiment(client, experiment_name)]
            source = "db"
        return await _search_runs(
            client,
            [value for value in experiments if value is not None],
            stage,
            source,
            limit=10,
            page_token=page_token,
        )


async def skin_evaluation_runs(uri: str, experiment_name: str) -> list[dict]:
    async with httpx.AsyncClient(base_url=uri, timeout=3.0, trust_env=False) as client:
        experiment_id = await _find_experiment(client, experiment_name)
        if experiment_id is None:
            return []
        query = {
            "experiment_ids": [experiment_id],
            "filter": (
                "attributes.status = 'FINISHED' AND tags.`skin.stage` = 'archived-evaluation'"
            ),
            "order_by": ["attributes.start_time DESC"],
            "max_results": 100,
        }
        runs = []
        while True:
            response = await client.post("api/2.0/mlflow/runs/search", json=query)
            response.raise_for_status()
            page = response.json()
            runs.extend(page.get("runs", []))
            if not page.get("next_page_token"):
                return runs
            query["page_token"] = page["next_page_token"]
