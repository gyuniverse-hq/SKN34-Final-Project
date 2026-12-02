"""Publish an AR pipeline report to the configured MLflow Tracking server."""

import logging
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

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
