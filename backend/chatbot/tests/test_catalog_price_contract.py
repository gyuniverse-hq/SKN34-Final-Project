"""Reject malformed upstream JSON prices instead of manufacturing catalog facts."""

from datetime import datetime

import httpx
import pytest

from app.clients.catalog_client import CatalogClient
from app.core.errors import UpstreamError
from app.schemas.catalog import OptionSearchRequest
from app.services.beauty_consultation_service import option_price_matches_basis
from tests.test_beauty_consultation import product
from tests.test_common_specialist_contracts import option_result


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("amount", [24000, 36800])
@pytest.mark.parametrize(
    "fault",
    [None, "reason", "source", "version", "time", "future", "amount", "floor", "current", "option"],
)
async def test_http_option_reference_requires_exact_snapshot_proof(monkeypatch, amount, fault):
    from datetime import UTC

    request = OptionSearchRequest(
        product_ids=["p1"],
        option_scope=[{"productId": "p1", "optionId": "sale-1"}],
        max_price_krw=30000,
        price_basis="current_offer" if fault == "current" else "catalog_reference",
    )
    options = option_result()
    options.effective_request = request
    options.checked_at = datetime(2026, 11, 25, tzinfo=UTC)
    item = options.items[0]
    item.checks[0].source_version = item.source_version
    price = item.price
    price.amount_krw = amount
    price.requested_basis = "catalog_reference"
    price.observed_at = datetime(2026, 11, 1, tzinfo=UTC)
    check = item.checks[-1]
    check.reason = "registered_option_reference"
    check.verdict = "MATCH" if amount <= 30000 else "NOT_MATCH"
    check.source_ref, check.source_version = price.source_ref, price.source_version
    item.group = "ELIGIBLE" if amount <= 30000 else "EXCLUDED"
    options.excluded_count = int(amount > 30000)
    if amount > 30000:
        options.products = []
    payload = options.model_dump(mode="json", by_alias=True)
    raw = payload["items"][0]
    if fault == "reason":
        raw["checks"][-1]["reason"] = "requested_price_basis"
    elif fault == "source":
        raw["checks"][-1]["sourceRef"] = "different"
    elif fault == "version":
        raw["checks"][-1]["sourceVersion"] = "different"
    elif fault == "time":
        raw["price"]["observedAt"] = None
    elif fault == "future":
        raw["price"]["observedAt"] = "2099-01-01T00:00:00Z"
    elif fault == "amount":
        raw["price"]["amountKRW"] = 40000 if amount <= 30000 else 10000
    elif fault == "floor":
        raw["price"]["observedBasis"] = "catalog_reference"
        raw["price"]["sourceRef"] = raw["checks"][-1]["sourceRef"] = "/api/products/p1"
    elif fault == "option":
        raw["optionId"] = "other-option"
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
            **kwargs,
        ),
    )
    if fault:
        with pytest.raises(UpstreamError):
            await CatalogClient("http://catalog.test").search_options(request)
    else:
        result = await CatalogClient("http://catalog.test").search_options(request)
        assert result.items[0].price.amount_krw == amount
        assert result.items[0].price.observed_basis == "collected_snapshot"


@pytest.mark.parametrize("fault", [None, "unknown", "reason", "source", "version", "time", "basis"])
def test_registered_reference_requires_matching_option_price_proof(fault):
    item = option_result().items[0].model_copy(deep=True)
    item.price.requested_basis = "catalog_reference"
    item.price.observed_at_raw = datetime(2026, 10, 27, 18, 38, 19)
    check = item.checks[-1]
    check.reason = "registered_option_reference"
    check.source_ref = item.price.source_ref
    check.source_version = item.price.source_version
    if fault == "unknown":
        check.verdict = "UNKNOWN"
    elif fault == "reason":
        check.reason = "option_price_unavailable"
    elif fault == "source":
        check.source_ref = "another-source"
    elif fault == "version":
        check.source_version = "another-version"
    elif fault == "time":
        item.price.observed_at_raw = None
    elif fault == "basis":
        item.price.requested_basis = "current_offer"
    assert option_price_matches_basis(item, "catalog_reference") is (fault is None)


def test_product_reference_fallback_cannot_complete_an_option_budget():
    item = option_result().items[0].model_copy(deep=True)
    item.price.requested_basis = item.price.observed_basis = "catalog_reference"
    item.price.amount_krw = 8000
    item.checks[-1].verdict = "UNKNOWN"
    item.checks[-1].reason = "option_price_unavailable"
    assert not option_price_matches_basis(item, "catalog_reference")


@pytest.mark.anyio
@pytest.mark.parametrize("value", [True, False, "15000", "0", 15000.0, 15000.5, None])
@pytest.mark.parametrize("operation", ["search", "detail"])
async def test_upstream_price_requires_json_integer(monkeypatch, value, operation):
    row = product("typed-price", 15000).model_dump(by_alias=True)
    row["priceKRW"] = value
    original = httpx.AsyncClient

    def handler(request):
        data = {"products": [row]} if request.url.path == "/api/products" else {"product": row}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )
    client = CatalogClient("http://catalog.test")
    with pytest.raises(UpstreamError):
        if operation == "search":
            await client.search_products(category="lip")
        else:
            await client.get_product("typed-price")


@pytest.mark.anyio
@pytest.mark.parametrize("value", [0, 1, 15000, -1])
async def test_integer_prices_keep_existing_unknown_nonpositive_contract(monkeypatch, value):
    row = product("integer-price", value).model_dump(by_alias=True)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"product": row})),
            **kwargs,
        ),
    )
    result = await CatalogClient("http://catalog.test").get_product("integer-price")
    assert result.price_krw == value and type(result.price_krw) is int
