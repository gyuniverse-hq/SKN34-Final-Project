"""Read-only caution replay checks; never regenerate or rewrite a committed turn."""

import asyncio
from time import time

import httpx

from app.clients.knowledge_client import KnowledgeClient
from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.schemas.input_guard_caution import CautionEvidenceReceipt
from app.services.input_guard_caution_service import (
    caution_answer_only,
    caution_fingerprint,
    caution_knowledge_fingerprint,
    limited_caution_response,
    reviewed_caution_sources,
)

CAUTION_HISTORY_UNAVAILABLE = (
    "[이전 의료 주의 답변은 근거를 다시 확인해야 하므로 모델 입력에서 제외되었습니다.]"
)


def check_caution_replay(response, binding, input_text_fingerprint):
    """Validate server persistence and current review, independently of source HTTP rights."""
    receipt = response._caution_evidence
    if receipt is None:
        if limited_caution_response(response):
            return None
        raise ValueError("Legacy caution answer has no evidence receipt")
    receipt = CautionEvidenceReceipt.model_validate(receipt.model_dump(mode="json"))
    if (
        not caution_answer_only(response)
        or receipt.binding != binding
        or receipt.input_text_fingerprint != input_text_fingerprint
        or receipt.answer_fingerprint != caution_fingerprint(response.answer)
        or response.knowledge is None
        or receipt.knowledge_fingerprint
        != caution_knowledge_fingerprint(response.knowledge, version=receipt.version)
        or response.products
        or response.ar_result is not None
        or response.memory_proposal is not None
        or response.applied_memories
    ):
        raise ValueError("Caution answer no longer matches its receipt")
    if receipt.kind == "LIMITED":
        if not limited_caution_response(response):
            raise ValueError("Limited caution answer changed")
        return receipt
    evidence = response.knowledge.evidence
    if (
        not response.knowledge.claims
        or response.knowledge.findings
        or {source.evidence_id for source in receipt.sources} != {e.id for e in evidence}
        or len({e.id for e in evidence}) != len(evidence)
    ):
        raise ValueError("Grounded caution evidence changed")
    approvals = reviewed_caution_sources()
    for source in receipt.sources:
        ref = next(e for e in evidence if e.id == source.evidence_id)
        loc = source.location
        if (
            (
                loc.document_id,
                loc.source_version,
                loc.chunk_id,
                loc.block_order,
                loc.start_utf16,
                loc.end_utf16,
            )
            != (
                ref.document_id,
                ref.source_version,
                ref.chunk_id,
                ref.block_order,
                ref.start_utf16,
                ref.end_utf16,
            )
            or source.expires_at <= time()
            or not any(
                s.matches(ref)
                and s.extraction_id == loc.extraction_id
                and s.fingerprint() == source.approval_fingerprint
                and float(s.expires_at) == source.expires_at
                for s in approvals
            )
        ):
            raise ValueError("Caution review expired, withdrawn or changed")
    return receipt


async def revalidate_caution_replay(response, binding, input_text_fingerprint, *, retrieval=None):
    """Only the internal original-passage endpoint is called; no embedding or paid model."""
    try:
        receipt = check_caution_replay(response, binding, input_text_fingerprint)
        if receipt is None or receipt.kind == "LIMITED":
            return
        if retrieval is None:
            settings = get_settings()
            if not settings.g5_internal_token:
                raise ValueError("Caution source access unavailable")
            async with httpx.AsyncClient(
                base_url=settings.catalog_api_url.rstrip("/") + "/internal/knowledge/",
                headers={"X-G5-Token": settings.g5_internal_token},
                timeout=httpx.Timeout(3, connect=1),
                follow_redirects=False,
            ) as local:
                return await revalidate_caution_replay(
                    response,
                    binding,
                    input_text_fingerprint,
                    retrieval=KnowledgeClient(local),
                )
        locations = [source.location for source in receipt.sources]
        async with asyncio.timeout(3):
            originals = await retrieval.context(locations)
        if len(originals) != len(locations):
            raise ValueError("Caution original missing")
        for source, original in zip(receipt.sources, originals, strict=True):
            ref = next(e for e in response.knowledge.evidence if e.id == source.evidence_id)
            blocks = {block.block_order: block for block in original.blocks}
            block = blocks.get(ref.block_order)
            if (
                original.source != source.location
                or block is None
                or len(blocks) != len(original.blocks)
                or block.source_locator != ref.source_locator
            ):
                raise ValueError("Caution original identity changed")
            raw = block.text.encode("utf-16-le")
            if (
                not 0 <= ref.start_utf16 < ref.end_utf16 <= len(raw) // 2
                or raw[ref.start_utf16 * 2 : ref.end_utf16 * 2].decode("utf-16-le") != ref.quote
            ):
                raise ValueError("Caution quote changed")
        check_caution_replay(response, binding, input_text_fingerprint)
    except (ValueError, TypeError, KeyError, TimeoutError, UpstreamError, httpx.HTTPError) as exc:
        raise ApiError(
            503,
            "Caution evidence needs revalidation",
            "guard_context_unavailable",
        ) from exc


def caution_history_text(response, binding, input_text_fingerprint):
    # Display history stays intact. Medical claims require fresh retrieval on a new question;
    # user-reported conditions remain in the paired user message and safety state.
    try:
        check_caution_replay(response, binding, input_text_fingerprint)
        if limited_caution_response(response):
            return response.answer
    except (ValueError, TypeError):
        pass
    return CAUTION_HISTORY_UNAVAILABLE
