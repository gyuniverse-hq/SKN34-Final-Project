import pytest

from app.services import ar_palette_tracking_service as tracking
from app.services.ar_palette_training_service import summarize_experiment


@pytest.fixture
def published(monkeypatch):
    calls = []

    def publish(uri, experiment_name, run_name, **payload):
        calls.append((uri, experiment_name, run_name, payload))
        return "test-run"

    monkeypatch.setattr(tracking, "publish_run", publish)
    return calls


def test_skipped_training_logs_counts_and_reason_without_dataset(tmp_path, published):
    report = {
        "status": "skipped",
        "reason": "insufficient_collection_days",
        "source": "db",
        "rows": 2,
        "collection_days": 10,
        "required_collection_days": 30,
        "members": 1,
        "member_id": "private-member",
    }
    run = tracking.track_report(
        "train",
        report,
        tmp_path,
        tracking_uri="http://mlflow:5000",
        experiment_name="ar-tracking",
        code_revision="commit",
    )

    assert run == "test-run"
    assert published == [
        (
            "http://mlflow:5000",
            "ar-tracking",
            "train",
            {
                "tags": {
                    "ar.stage": "train",
                    "ar.data_source": "db",
                    "ar.status": "skipped",
                    "ar.skip_reason": "insufficient_collection_days",
                },
                "params": {"code_revision": "commit"},
                "metrics": {
                    "rows": 2,
                    "members": 1,
                    "collection_days": 10,
                    "required_collection_days": 30,
                },
                "artifacts": [],
            },
        ),
    ]


@pytest.mark.parametrize("measure_purchase", [False, True])
def test_ab_logs_existing_result_and_only_available_metrics(tmp_path, published, measure_purchase):
    rows = [
        {
            "arm": arm,
            "member_id": f"private-member-{arm}",
            "added_to_cart": True,
            "purchased": arm == "B",
            "fallback": False,
            "empty": False,
            "served_rule": arm == "A",
            "model_versions": ["m-test"] if arm == "B" else [],
        }
        for arm in ("A", "B")
    ]
    report = {
        "experiment": "pilot",
        "start": "2026-11-01T00:00:00+00:00",
        "end": "2026-11-15T00:00:00+00:00",
        "as_of": "2026-11-16T00:00:00+00:00",
        "min_sessions_per_arm": 5,
        "min_lift": 0.01,
        "purchase_window_seconds": 172800 if measure_purchase else None,
        "pending_sessions": 2,
        **summarize_experiment(rows, measure_purchase=measure_purchase),
    }
    tracking.track_report(
        "experiment",
        report,
        tmp_path / "report.json",
        tracking_uri="http://mlflow:5000",
        experiment_name="ar-tracking",
        code_revision=None,
    )

    payload = published[0][3]
    assert payload["tags"]["ar.experiment"] == "pilot"
    assert payload["tags"]["ar.ab_result"] == "pending"
    assert payload["metrics"]["A.sessions"] == payload["metrics"]["B.sessions"] == 1
    assert payload["metrics"]["pending_sessions"] == 2
    if measure_purchase:
        assert payload["metrics"]["A.session_to_purchase_rate"] == 0
        assert payload["metrics"]["B.session_to_purchase_rate"] == 1
        assert payload["metrics"]["session_to_purchase_lift"] == 1
    else:
        assert not any("purchase" in metric for metric in payload["metrics"])
    assert payload["artifacts"] == []
    assert "private-member" not in repr(payload)
