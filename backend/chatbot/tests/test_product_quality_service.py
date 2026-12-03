"""Requirement/fact alignment; synthetic structured model output, not intent accuracy."""

import json
from unittest.mock import AsyncMock

import pytest

from app.schemas.catalog import CatalogProductFactResponse
from app.schemas.consultation_request import UnresolvedRequirement
from app.services.consultation_request_contract import ContractViolation
from app.services.product_quality_service import assess_product_qualities
from tests.test_beauty_consultation import product


@pytest.fixture
def anyio_backend():
    return "asyncio"


def source():
    return CatalogProductFactResponse.model_validate(
        {
            "products": [
                {
                    "product": product("a", 15000).model_dump(mode="json", by_alias=True),
                    "facts": [
                        {
                            "productId": "a",
                            "evidenceId": "f1",
                            "title": "Coverage",
                            "text": "Covers visible marks",
                            "source": "https://source.test/a",
                            "sourceType": "collected_review_summary",
                            "sourceVersion": "a" * 64,
                            "collectedAt": "2026-12-01T00:00:00",
                        }
                    ],
                }
            ],
            "exhaustive": False,
        }
    )


def requirement():
    return (UnresolvedRequirement(requirement_id="R1", text="strong coverage", quote="fixture"),)


def decision(**changes):
    return {
        "product_id": "a",
        "requirement_id": "R1",
        "verdict": "MATCH",
        "evidence_id": "f1",
        "quote": "Covers visible marks",
        **changes,
    }


@pytest.mark.anyio
async def test_quality_judgment_keeps_product_requirement_source_and_verbatim_quote():
    model = AsyncMock()
    model.complete.return_value = json.dumps({"decisions": [decision()]})
    checks = await assess_product_qualities(model, requirement(), source())
    check = checks[("a", "R1")]
    assert check.verdict == "MATCH" and check.source_ref == "https://source.test/a"
    assert check.evidence_id == "f1" and check.source_version == "a" * 64
    material = json.loads(model.complete.call_args.args[0][1]["content"])
    assert material["requirements"][0]["requirement_id"] == "R1"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changes",
    [
        {"product_id": "other"},
        {"requirement_id": "other"},
        {"evidence_id": "other"},
        {"quote": "invented claim"},
    ],
)
async def test_quality_rejects_wrong_scope_or_ungrounded_evidence(changes):
    model = AsyncMock()
    model.complete.return_value = json.dumps({"decisions": [decision(**changes)]})
    with pytest.raises(ContractViolation):
        await assess_product_qualities(model, requirement(), source())


@pytest.mark.anyio
@pytest.mark.parametrize("decisions", [[], [decision(), decision()]])
async def test_quality_requires_every_pair_once(decisions):
    model = AsyncMock()
    model.complete.return_value = json.dumps({"decisions": decisions})
    with pytest.raises(ContractViolation):
        await assess_product_qualities(model, requirement(), source())


@pytest.mark.anyio
async def test_unknown_remains_unknown_and_has_no_claimed_source():
    model = AsyncMock()
    model.complete.return_value = json.dumps(
        {
            "decisions": [
                decision(
                    verdict="UNKNOWN",
                    evidence_id=None,
                    quote=None,
                )
            ]
        }
    )
    check = (await assess_product_qualities(model, requirement(), source()))[("a", "R1")]
    assert check.verdict == "UNKNOWN" and check.source_ref is None
