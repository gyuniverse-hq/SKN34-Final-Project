"""Admin Ops summary service unit checks (no live chatbot)."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.core.config import Settings
from app.services.admin_ops_service import AdminOpsService


@pytest.mark.anyio
@pytest.mark.parametrize("has_production", [False, True])
async def test_mlflow_keeps_synthetic_training_separate_from_production(
    monkeypatch, has_production
):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/experiments/get-by-name"):
            name = request.url.params["experiment_name"]
            if name == "ar-palette-recommendation-smoke":
                return httpx.Response(200, json={"experiment": {"experiment_id": "8"}})
            assert name == "ar-palette-recommendation"
            if has_production:
                return httpx.Response(200, json={"experiment": {"experiment_id": "7"}})
            return httpx.Response(404, json={"error_code": "RESOURCE_DOES_NOT_EXIST"})
        assert request.url.path.endswith("/runs/search")
        body = json.loads(request.content)
        assert body["max_results"] == 1
        assert "attributes.status = 'FINISHED'" in body["filter"]
        if "tags.`ar.data_source` = 'synthetic'" in body["filter"]:
            assert body["experiment_ids"] == (["7", "8"] if has_production else ["8"])
            assert "tags.`ar.stage` = 'train'" in body["filter"]
            tags = {"ar.status": "candidate_created"}
            metrics = {"candidate_ndcg_at_3": 1}
        elif "tags.`ar.stage` = 'train'" in body["filter"]:
            assert has_production and body["experiment_ids"] == ["7"]
            assert "tags.`ar.data_source` = 'db'" in body["filter"]
            tags = {"ar.status": "candidate_created", "ar.offline_result": "passed"}
            metrics = {"baseline_ndcg_at_3": 0.6, "candidate_ndcg_at_3": 0.8}
        else:
            assert has_production and body["experiment_ids"] == ["7"]
            assert "tags.`ar.data_source` = 'db'" in body["filter"]
            assert "tags.`ar.stage` = 'experiment'" in body["filter"]
            tags = {"ar.experiment": "pilot", "ar.ab_result": "pending"}
            metrics = {"A.sessions": 10, "B.sessions": 11, "A.session_to_purchase_rate": 0.0}
        return httpx.Response(
            200,
            json={
                "runs": [
                    {
                        "info": {"start_time": "1795584000000", "artifact_uri": "internal-path"},
                        "data": {
                            "tags": [
                                {"key": key, "value": value}
                                for key, value in {**tags, "member": "private-member"}.items()
                            ],
                            "metrics": [
                                {"key": key, "value": value} for key, value in metrics.items()
                            ],
                        },
                    }
                ]
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(MagicMock(), Settings(admin_mlflow_internal_url="http://mlflow:5000"))
    result = (await service.mlflow()).model_dump(by_alias=True)
    assert result["status"] == "ready"
    assert result["syntheticTraining"]["candidateNdcgAt3"] == 1
    if has_production:
        assert result["training"]["candidateNdcgAt3"] == 0.8
        assert result["ab"]["result"] == "pending"
        assert result["ab"]["aPurchaseRate"] == 0.0
        assert result["ab"]["bPurchaseRate"] is None
    else:
        assert result["training"] is None and result["ab"] is None
    assert "private-member" not in repr(result)
    assert "internal-path" not in repr(result)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "payload", "status"),
    [
        (404, {"error_code": "RESOURCE_DOES_NOT_EXIST"}, "ready"),
        (503, {"detail": "private upstream diagnostics"}, "unavailable"),
    ],
)
async def test_mlflow_distinguishes_empty_experiment_from_unavailable(
    monkeypatch, code, payload, status
):
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(code, json=payload))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(transport=transport, **kw))
    service = AdminOpsService(MagicMock(), Settings(admin_mlflow_internal_url="http://mlflow:5000"))
    assert (await service.mlflow()).model_dump() == {
        "status": status,
        "training": None,
        "synthetic_training": None,
        "ab": None,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["train", "experiment"])
async def test_mlflow_history_paginates_through_allowed_experiments(monkeypatch, stage):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            name = request.url.params["experiment_name"]
            return httpx.Response(
                200, json={"experiment": {"experiment_id": "8" if name.endswith("-smoke") else "7"}}
            )
        body = json.loads(request.content)
        assert body["page_token"] == "previous"
        assert body["max_results"] == 10
        assert body["order_by"] == ["attributes.start_time DESC"]
        assert f"tags.`ar.stage` = '{stage}'" in body["filter"]
        if stage == "train":
            assert body["experiment_ids"] == ["7", "8"]
            source, status = "synthetic", {"ar.status": "candidate_created"}
            params = {"dataset_sha256": "a" * 64, "model_sha256": "b" * 64}
            metrics = {"evaluation.rows": 18, "baseline_hit_at_1": 0, "candidate_hit_at_1": 1}
        else:
            assert (
                body["experiment_ids"] == ["7"] and "tags.`ar.data_source` = 'db'" in body["filter"]
            )
            source, status = "db", {"ar.ab_result": "pending", "ar.experiment": "pilot"}
            params = {"start": "2026-11-01T00:00:00+00:00"}
            metrics = {"A.sessions": 5, "B.sessions": 6}
        return httpx.Response(
            200,
            json={
                "next_page_token": "next",
                "runs": [
                    {
                        "info": {"run_id": "run1", "start_time": 1795584000000},
                        "data": {
                            "tags": [
                                {"key": k, "value": v}
                                for k, v in {**status, "ar.data_source": source}.items()
                            ],
                            "params": [
                                {"key": k, "value": v}
                                for k, v in {**params, "raw_data": "private-row"}.items()
                            ],
                            "metrics": [{"key": k, "value": v} for k, v in metrics.items()],
                        },
                    }
                ],
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(MagicMock(), Settings(admin_mlflow_internal_url="http://mlflow:5000"))
    result = (await service.mlflow_history(stage, "previous")).model_dump(
        by_alias=True, mode="json"
    )
    assert result["status"] == "ready" and result["nextPageToken"] == "next"
    run = result["runs"][0]
    assert run["runId"] == "run1"
    if stage == "train":
        assert run["source"] == "synthetic" and run["ab"] is None
        assert run["training"]["datasetSha256"] == "a" * 64
        assert run["training"]["evaluationRows"] == 18
        assert run["training"]["candidateHitAt1"] == 1
    else:
        assert run["source"] == "db" and run["training"] is None
        assert run["ab"]["start"] == "2026-11-01T00:00:00Z"
        assert run["ab"]["result"] == "pending"
        assert run["ab"]["purchaseLift"] is None
    assert "private-row" not in repr(result)


@pytest.mark.anyio
async def test_chatbot_reports_unconfigured_without_base_url(tmp_path: Path):
    settings = Settings(
        admin_enabled=True,
        admin_lip_eval_dir=tmp_path,
        chatbot_base_url=None,
    )
    service = AdminOpsService(MagicMock(), settings)
    result = await service.chatbot()
    assert result.configured is False
    assert result.error


@pytest.mark.anyio
async def test_chatbot_exposes_only_allowed_probe_metadata(monkeypatch):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        assert request.url.path == "/readyz"
        return httpx.Response(
            503,
            json={
                "ok": False,
                "graph": False,
                "redis": True,
                "catalog": False,
                "llmConfigured": False,
                "llmModel": "gpt-model",
                "promptVersions": {"g1": "g1-ko-v7", "knowledge": "contains a question"},
                "question": "private content",
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(
        MagicMock(),
        Settings(
            chatbot_base_url="http://chatbot:8000",
            chatbot_ops_token=None,
            admin_langfuse_project_url="https://cloud.langfuse.com/project/example",
        ),
    )
    result = (await service.chatbot()).model_dump(by_alias=True)
    assert result["healthz"] == {"ok": True, "status": 200}
    assert result["readyz"] == {"ok": False, "status": 503}
    assert result["dependencies"] == {"redis": True, "catalog": False, "llmConfigured": False}
    assert result["runtime"] == {"llmModel": "gpt-model", "promptVersions": {"g1": "g1-ko-v7"}}
    assert result["langfuseProjectUrl"] == "https://cloud.langfuse.com/project/example"
    assert "graph" not in str(result)
    assert "private content" not in str(result)


@pytest.mark.anyio
async def test_chatbot_rejects_urls_containing_credentials_or_query():
    service = AdminOpsService(
        MagicMock(),
        Settings(
            chatbot_base_url="http://secret@chatbot:8000",
            admin_langfuse_project_url="https://cloud.langfuse.com/project/example?token=private",
        ),
    )
    result = await service.chatbot()
    assert not result.configured
    assert result.base_url is None
    assert result.langfuse_project_url is None


@pytest.mark.anyio
async def test_chatbot_probes_reject_non_json_gateway_responses(monkeypatch):
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="private proxy body"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(transport=transport, **kw))
    service = AdminOpsService(
        MagicMock(), Settings(chatbot_base_url="http://chatbot:8000", chatbot_ops_token=None)
    )
    result = await service.chatbot()
    assert result.healthz and not result.healthz.ok
    assert result.readyz and not result.readyz.ok
    assert result.runtime is None


@pytest.mark.anyio
@pytest.mark.parametrize("available", [True, False])
async def test_chatbot_traffic_uses_the_private_server_endpoint(monkeypatch, available):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/internal/chat-ops/traffic":
            assert "X-Chatbot-Ops-Token" not in request.headers
            return httpx.Response(200, json={"ok": True})
        assert request.headers["X-Chatbot-Ops-Token"] == "test-ops-token"
        if not available:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "windowHours": 24,
                "regular": {"requests": 5, "serverErrors": 0, "averageLatencyMs": 10.0},
                "smoke": {"requests": 3, "serverErrors": 1, "averageLatencyMs": 20.0},
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(
        MagicMock(),
        Settings(chatbot_base_url="http://chatbot:8000", chatbot_ops_token="test-ops-token"),
    )
    result = await service.chatbot()
    assert result.readyz and result.readyz.ok
    assert result.traffic_status == ("ready" if available else "unavailable")
    if available:
        assert result.traffic and result.traffic.smoke.server_errors == 1
    else:
        assert result.traffic is None
    assert "test-ops-token" not in result.model_dump_json()


@pytest.mark.anyio
async def test_system_reports_lip_dir_and_admin_flag(tmp_path: Path):
    settings = Settings(
        env="local",
        admin_enabled=True,
        admin_lip_eval_dir=tmp_path,
        cors_origins=["http://127.0.0.1:5173"],
    )
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value="0036")))
    service = AdminOpsService(session, settings)
    result = await service.system()
    assert result["adminEnabled"] is True
    assert result["alembicHead"] == "0036"
    assert result["lipEvalDirExists"] is True
    assert result["corsOriginCount"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "payload", "state"),
    [
        (200, None, "unconfigured"),
        (503, {}, "unavailable"),
        (200, {"calls": 3, "costUsd": None, "tokens": 10}, "ready"),
        (200, {"calls": -1}, "unavailable"),
    ],
)
async def test_model_usage_preserves_availability(monkeypatch, code, payload, state):
    def respond(request):
        assert request.url.path == "/internal/chat-ops/model-usage"
        assert request.headers["X-Chatbot-Ops-Token"] == "test-ops-token"
        if payload is None:
            return httpx.Response(code, content="null")
        return httpx.Response(code, json=payload)

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(transport=transport, **kw))
    settings = Settings(chatbot_base_url="http://chatbot", chatbot_ops_token="test-ops-token")
    result = await AdminOpsService(MagicMock(), settings).model_usage()
    assert result.status == state
    assert bool(result.usage) == (state == "ready")
