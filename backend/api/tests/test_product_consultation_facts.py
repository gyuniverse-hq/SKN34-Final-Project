"""Internal review facts: real route/service with synthetic rows and no paid calls."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.core.cache import NullCache
from app.core.config import get_settings
from app.main import create_app
from app.repositories.catalog_repository import CatalogRepository
from app.schemas.product_consultation import (
    ProductFacts,
    ProductFactSearch,
    ProductReviewFact,
)
from app.services.catalog_service import CatalogService, get_catalog_service
from tests.conftest import make_product


@pytest.fixture
def anyio_backend():
    return "asyncio"


def facts():
    product = make_product("a", "base", [])
    return ProductFacts(
        product=product,
        facts=[
            ProductReviewFact(
                evidenceId="fixture-review",
                productId="a",
                title="Fixture property",
                text="Synthetic review description",
                source="https://source.test/a",
                sourceVersion="a" * 64,
                collectedAt=datetime(2026, 12, 1),
            )
        ],
    )


def test_product_facts_route_requires_existing_internal_authority(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "g5_enabled", True)
    monkeypatch.setattr(settings, "g5_internal_token", "synthetic-token")
    monkeypatch.setattr(settings, "skincare_refresh_enabled", False)
    store = SimpleNamespace(consultation_facts=AsyncMock(return_value=[facts()]))
    app = create_app()
    app.dependency_overrides[get_catalog_service] = lambda: CatalogService(store, NullCache(), 60)
    with TestClient(app) as client:
        path = "/internal/knowledge/product-facts/search"
        assert client.post(path, json={"category": "base"}).status_code == 403
        result = client.post(
            path, json={"category": "base"}, headers={"X-G5-Token": "synthetic-token"}
        )
        assert result.status_code == 200, result.text
        row = result.json()["products"][0]
        assert row["facts"][0]["productId"] == row["product"]["id"]
        assert result.json()["exhaustive"] is False
        assert "synthetic-token" not in result.text
        assert (
            client.post(
                path,
                json={"category": "base", "limit": 7},
                headers={"X-G5-Token": "synthetic-token"},
            ).status_code
            == 400
        )
        monkeypatch.setattr(settings, "g5_enabled", False)
        assert client.post(path, json={"category": "base"}).status_code == 404


@pytest.mark.anyio
async def test_product_fact_service_rejects_another_products_evidence():
    row = facts()
    row.facts[0].product_id = "other"
    store = SimpleNamespace(consultation_facts=AsyncMock(return_value=[row]))
    with pytest.raises(ValueError, match="outside request scope"):
        await CatalogService(store, NullCache(), 60).consultation_facts(
            ProductFactSearch(category="base"),
        )


@pytest.mark.anyio
async def test_repository_reads_bounded_latest_source_rows_without_writes():
    product = facts().product
    review = SimpleNamespace(
        seq=1,
        collected_at=datetime(2026, 12, 1),
        title="Fixture",
        description="Actual fixture statement",
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=Mock(
                all=Mock(return_value=[(product, "https://source.test/a", review)]),
            )
        )
    )
    rows = await CatalogRepository(session).consultation_facts(
        ProductFactSearch(category="base", maxPriceKRW=30000),
    )
    assert rows[0].facts[0].text == review.description
    assert rows[0].facts[0].source == "https://source.test/a"
    statement = session.execute.call_args.args[0]
    assert statement.is_select and statement.get_execution_options()["autoflush"] is False
    assert "max(" in str(statement) and statement._limit_clause.value == 72


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["FixtureKind", "에센스"])
async def test_scoped_skin_ranking_filters_kind_before_reusing_existing_algorithm(
    monkeypatch,
    query,
):
    from app.schemas.skincare import SkincareProfileRequest
    from app.services.skincare_service import recommend_hybrid

    selected = SimpleNamespace(
        product=make_product("a", "skincare", [], name=query),
        subcategory="essence",
    )
    other = SimpleNamespace(
        product=make_product(
            "b",
            "skincare",
            [],
            name=query if query == "에센스" else "OtherKind",
        ),
        subcategory="cream",
    )
    snapshot = Mock()
    snapshot.options = [other, selected]
    filtered = SimpleNamespace(options=[selected])
    snapshot.model_copy.return_value = filtered
    goal = SkincareProfileRequest(
        detectedConcerns=[{"goal": "dryness", "sources": ["conversation"]}],
    )
    empty = recommend_hybrid(None, goal)
    ranking = Mock(return_value=empty)
    monkeypatch.setattr("app.services.catalog_service.recommend_hybrid", ranking)
    store = SimpleNamespace(consultation_skincare_snapshot=AsyncMock(return_value=snapshot))
    result = await CatalogService(store, NullCache(), 60).consultation_facts(
        ProductFactSearch(category="skincare", query=query, skincare=goal),
    )
    assert snapshot.model_copy.call_args.kwargs["update"]["options"] == [selected]
    ranking.assert_called_once_with(filtered, goal)
    assert snapshot.options == [other, selected] and result.recommendation == empty
