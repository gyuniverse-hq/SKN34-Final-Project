import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from pydantic import TypeAdapter

from app.schemas.admin import SkinEvaluation
from app.services import skin_evaluation_service as service

ARCHIVE = Path(__file__).resolve().parents[3] / "reports/skin-analysis/archived-evaluations.json"


@pytest.mark.anyio
async def test_archived_scores_round_trip_through_tracking_contract(monkeypatch):
    models = TypeAdapter(list[SkinEvaluation]).validate_json(ARCHIVE.read_bytes())
    publish = Mock(return_value="run")
    monkeypatch.setattr(service, "publish_run", publish)
    runs = []
    for model in models:
        service.publish_evaluation("http://tracking", model)
        call = publish.call_args
        assert call.args == ("http://tracking", "skin-analysis", model.version)
        assert call.kwargs["artifacts"] == []
        runs.append(
            {
                "data": {
                    group: [{"key": k, "value": v} for k, v in call.kwargs[group].items()]
                    for group in ("metrics", "params")
                }
            }
        )

    def respond(request):
        if request.url.path.endswith("get-by-name"):
            assert request.url.params["experiment_name"] == "skin-analysis"
            return httpx.Response(200, json={"experiment": {"experiment_id": "7"}})
        body = json.loads(request.content)
        assert body["experiment_ids"] == ["7"]
        assert "FINISHED" in body["filter"] and "archived-evaluation" in body["filter"]
        if "page_token" not in body:
            return httpx.Response(200, json={"runs": runs[:1], "next_page_token": "page2"})
        assert body["page_token"] == "page2"
        return httpx.Response(200, json={"runs": runs})

    transport = httpx.MockTransport(respond)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**kw, transport=transport))
    history = await service.evaluation_history("http://tracking")
    assert history.status == "ready"
    assert len(history.models) == len(models)
    for actual, expected in zip(history.models, models, strict=True):
        assert actual.version == expected.version
        assert actual.report == expected.report
        assert {r.task: r for r in actual.results} == {r.task: r for r in expected.results}
