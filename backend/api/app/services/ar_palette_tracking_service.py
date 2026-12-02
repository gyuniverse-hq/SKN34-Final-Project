"""Project aggregate AR pipeline results onto MLflow metrics and parameters."""

import math
from pathlib import Path

from app.clients.mlflow_client import publish_run
from app.core.ar_palette_artifacts import read_json

DEFAULT_EXPERIMENT = "ar-palette-recommendation"
DATA_METRICS = (
    "rows",
    "positive_impressions",
    "negative_impressions",
    "mixed_label_requests",
    "impression_cart_rate",
    "members",
    "positive_requests",
)
RANK_METRICS = (
    "positive_requests",
    "baseline_hit_at_1",
    "candidate_hit_at_1",
    "baseline_ndcg_at_3",
    "candidate_ndcg_at_3",
)
ARM_METRICS = (
    "sessions",
    "members",
    "cart_sessions",
    "rule_sessions",
    "fallback_sessions",
    "empty_sessions",
    "purchase_sessions",
    "cart_rate",
    "cart_to_purchase_rate",
    "session_to_purchase_rate",
)


def add_metrics(metrics, report, keys, prefix=""):
    for key in keys:
        value = report.get(key)
        if type(value) in (int, float) and math.isfinite(value):
            metrics[f"{prefix}{key}"] = value


def add_interval(metrics, key, interval):
    if interval is not None:
        metrics[f"{key}.low"], metrics[f"{key}.high"] = interval


def track_report(
    command: str,
    report: dict,
    output: Path,
    *,
    tracking_uri: str,
    experiment_name: str,
    code_revision: str | None,
) -> str:
    source = "synthetic" if command == "synthetic" else report.get("source", "db")
    tags = {
        "ar.stage": command,
        "ar.data_source": source,
        "ar.status": report.get("status", "completed"),
    }
    params = {
        key: report[key]
        for key in ("feature_version", "as_of", "label_window_seconds", "receipt_grace_seconds")
        if key in report
    }
    if code_revision:
        params["code_revision"] = code_revision
    metrics = {}
    artifacts = []
    add_metrics(metrics, report, DATA_METRICS)

    if command == "train":
        add_metrics(metrics, report, ("collection_days", "required_collection_days"))
        for split in ("development", "validation", "evaluation"):
            add_metrics(metrics, report.get(split, {}), DATA_METRICS, f"{split}.")
        if report["status"] == "skipped":
            tags["ar.skip_reason"] = report["reason"]
        else:
            offline = report["metrics"]
            add_metrics(metrics, offline, RANK_METRICS)
            add_interval(metrics, "hit_at_1_delta_ci95", offline["delta_ci95"])
            add_interval(metrics, "ndcg_at_3_delta_ci95", offline["ndcg_at_3_delta_ci95"])
            for zone in ("lip", "blush"):
                add_metrics(metrics, offline["by_zone"][zone], RANK_METRICS, f"{zone}.")
            tags["ar.offline_result"] = {True: "passed", False: "failed", None: "unconfigured"}[
                report["offline_pass"]
            ]
            manifest = read_json(output / "manifest.json")
            params.update(
                model_type=report["model_type"],
                baseline=report["baseline"],
                decision_metric=report["decision_metric"],
                search_method=manifest["search"]["method"],
                feature_version=manifest["feature_version"],
                dataset_sha256=manifest["dataset_sha256"],
                model_sha256=manifest["model_sha256"],
            )
            if data_as_of := manifest.get("data_as_of"):
                params["data_as_of"] = data_as_of
            params.update(
                {
                    f"min_{key}": value
                    for key, value in report["thresholds"].items()
                    if value is not None
                }
            )
            artifacts = [output / name for name in ("manifest.json", "metrics.json", "model.cbm")]
    elif command == "experiment":
        tags.update({"ar.experiment": report["experiment"], "ar.ab_result": report["result"]})
        for key in (
            "start",
            "end",
            "decision_metric",
            "min_sessions_per_arm",
            "min_lift",
            "purchase_window_seconds",
        ):
            if report[key] is not None:
                params[key] = report[key]
        add_metrics(metrics, report, ("pending_sessions",))
        add_metrics(metrics, {"cart_lift": report["lift"]}, ("cart_lift",))
        add_interval(metrics, "cart_lift_ci95", report["lift_ci95"])
        for arm in ("A", "B"):
            arm_report = report["arms"][arm]
            add_metrics(metrics, arm_report, ARM_METRICS, f"{arm}.")
            if arm_report["model_versions"]:
                params[f"{arm}.model_versions"] = ",".join(arm_report["model_versions"])
        purchase = report["purchase_metrics"]
        if isinstance(purchase, dict):
            for key in ("session_to_purchase_lift", "cart_to_purchase_lift"):
                add_metrics(metrics, purchase, (key,))
                add_interval(metrics, f"{key}_ci95", purchase[f"{key}_ci95"])

    return publish_run(
        tracking_uri,
        experiment_name,
        command,
        tags=tags,
        params=params,
        metrics=metrics,
        artifacts=artifacts,
    )
