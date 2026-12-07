"""G2 lifecycle only: explicit owner load/replay and one CAS store; no interpretation."""

import json
import secrets
import time
from dataclasses import dataclass
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.core.config import get_settings
from app.core.errors import ApiError
from app.repositories.owner_deletion_repository import legacy_owner_access
from app.repositories.session_input_guard_repository import (
    SessionGuardReservation,
    SessionInputGuardRepository,
)
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ChatSessionRef,
    ChatSessionState,
    PendingClarification,
)
from app.schemas.session_input_guard import InputGuardMarker, SessionGuardNormalCommit
from app.schemas.supervisor import ConditionCheck
from app.services.beauty_consultation_service import TEXT
from app.services.chat_session_preflight_service import ChatSessionPreflight
from app.services.session_input_guard_service import session_source_policy_fingerprint


@dataclass(frozen=True)
class LoadedSession:
    state: ChatSessionState | None
    ref: ChatSessionRef | None
    request_id: UUID
    fingerprint: str
    conversation_id: UUID | None
    load_error: ApiError | None
    replayed: ChatResponse | None = None


def cached_session_response(state):
    response = ChatResponse.model_validate(state.last_response)
    response.supervisor = state.last_supervisor
    response.tool_result = state.last_tool_result
    response._native_product_read = (
        state.native_product_read.model_copy(deep=True) if state.native_product_read else None
    )
    return response


async def load_session_scope(
    incoming: ChatRequest,
    owner: str | None,
    repo,
    *,
    consider_compound=False,
    owner_access=legacy_owner_access,
):
    if not owner or not owner.startswith(("user:", "guest:")):
        raise ApiError(401, "Chat principal required", "chat_session_owner_required")
    owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
    ref = incoming.chat_context.session if incoming.chat_context else None
    original = incoming._input_guard_original or incoming
    fingerprint = sha256(
        json.dumps(original.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    request_id = incoming.request_id or uuid5(
        NAMESPACE_URL, f"{owner}:{ref.session_id if ref else 'bootstrap'}:{fingerprint}"
    )
    execution = incoming._g7_execution
    conversation_id = execution.conversation_id if execution is not None else None
    state, load_error = None, None
    if ref is None:
        try:
            await repo.check_new_request(owner, request_id)
        except ApiError as exc:
            if exc.code != "chat_session_unavailable":
                raise
            load_error = exc
    if ref:
        try:
            async with owner_access(owner_id):
                state = await repo.load(owner, ref, conversation_id=conversation_id)
            if (
                incoming._memory_epoch is not None
                and state.memory_epoch != incoming._memory_epoch
                and (state.memory_epoch is not None or incoming._memory_epoch != 0)
            ):
                raise ApiError(410, "Chat session expired", "chat_session_expired")
            if (
                incoming._memory_generation is not None
                and state.memory_generation != incoming._memory_generation
            ):
                legacy_empty = {
                    sha256(b"enabled:").hexdigest(),
                    sha256(b"disabled").hexdigest(),
                }
                if (
                    state.memory_generation is not None
                    or incoming._memory_generation not in legacy_empty
                ):
                    raise ApiError(410, "Chat session expired", "chat_session_expired")
        except ApiError as exc:
            if exc.code == "chat_session_expired" and incoming._g7_execution is not None:
                # A fresh Catalog search may continue; old candidate ordinals remain invalid.
                if incoming.clarification_id is not None:
                    raise
                state = None
                ref = None
                load_error = exc
                await repo.check_new_request(owner, request_id)
            elif consider_compound or (
                incoming.locale == "ko" and get_settings().g1_supervisor_enabled
            ):
                # A supplied capability must be valid before any model or Catalog call.
                raise
            elif exc.code not in {"chat_session_unavailable", "chat_session_expired"}:
                raise
            else:
                load_error = exc
        if state:
            if state.native_product_read and state.native_product_read.requires_memory:
                raise ApiError(
                    409,
                    "Recommendation memory needs revalidation",
                    "consultation_state_transition_required",
                )
            if state.last_request_id == request_id:
                if incoming._input_guard_pending is not None:
                    raise ApiError(
                        409, "Guard replay requires its receipt", "guard_request_conflict"
                    )
                if state.last_fingerprint != fingerprint:
                    raise ApiError(409, "Request ID content changed", "chat_request_conflict")
                return LoadedSession(
                    state,
                    ref,
                    request_id,
                    fingerprint,
                    conversation_id,
                    load_error,
                    cached_session_response(state),
                )
            if ref.state_version != state.state_version or ref.result_set_id != state.result_set_id:
                raise ApiError(409, "Chat result set changed", "chat_session_conflict")
            incoming._native_product_read = (
                state.native_product_read.model_copy(deep=True)
                if state.native_product_read
                else None
            )
    commit = incoming._input_guard_pending
    if commit is not None:
        source = ChatSessionPreflight(
            owner,
            conversation_id,
            request_id,
            fingerprint,
            ref,
            state,
            load_error,
        )
        if (
            not isinstance(commit, SessionGuardNormalCommit)
            or commit.session_source_fingerprint != source.snapshot_fingerprint
        ):
            raise ApiError(409, "Guard session source changed", "guard_request_conflict")
    return LoadedSession(state, ref, request_id, fingerprint, conversation_id, load_error)


async def store_session_reply(
    req,
    owner,
    repo,
    state,
    ref,
    response,
    request_id,
    fingerprint,
    conversation_id,
    *,
    next_pending,
    renewed,
    owner_access=legacy_owner_access,
):
    if not owner or not owner.startswith(("user:", "guest:")):
        raise ApiError(401, "Chat principal required", "chat_session_owner_required")
    now = int(time.time())
    ctx = response.chat_context
    result = response.supervisor.result if response.supervisor else response.tool_result
    owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
    created = now if renewed else state.result_created_at
    ctx.issued_at = created
    token = ref.session_token if state else secrets.token_urlsafe(32)
    session_ref = ChatSessionRef(
        session_id=state.session_id if state else uuid4(),
        session_token=token,
        result_set_id=uuid4() if renewed else state.result_set_id,
        state_version=state.state_version + 1 if state else 1,
        expires_at=created + repo.ttl_seconds if renewed else state.expires_at,
    )
    draft = response._ingredient_clarification_draft
    response._ingredient_clarification_draft = None
    if draft is not None and next_pending is None and ctx.selected_product_id == draft.product_id:
        next_pending = PendingClarification(
            id=uuid4(),
            missing_slot="shade",
            product_id=draft.product_id,
            result_set_id=session_ref.result_set_id,
            created_request_id=request_id,
            created_state_version=session_ref.state_version,
            expires_at=session_ref.expires_at,
            ingredient_conditions=draft.ingredient_conditions,
        )
        response.pending_clarification = next_pending
    ctx.session = session_ref
    response.session_status = "stored"
    canonical = ctx.model_copy(deep=True, update={"session": None})
    evidence_refs = {
        r["productId"]: r
        for r in (state.evidence_refs if state else [])
        if r["productId"] in ctx.candidate_ids
        and ctx.shade_selections.get(r["productId"]) == r["shadeId"]
    }
    for r in response.ingredient_results or []:
        evidence_refs.pop(r.product_id, None)
        if r.verified:
            evidence_refs[r.product_id] = {
                "productId": r.product_id,
                "shadeId": r.shade_id,
                "evidenceId": r.evidence_id,
                "sourceVersion": r.source_version,
            }
    native_read = response._native_product_read
    if native_read is not None:
        native_read = native_read.model_copy(deep=True)
        previous_read = state.native_product_read if state else None
        if (
            previous_read is not None
            and not native_read.recommendation_evidence
            and native_read.operation == previous_read.operation == "recommend_profile"
            and native_read.recommendation_input == previous_read.recommendation_input
            and set(ctx.candidate_ids).issubset(state.context.candidate_ids)
        ):
            native_read.recommendation_evidence = previous_read.recommendation_evidence
        allowed_options = {
            (item.product_id, item.option_id)
            for item in (ctx.option_scope or [])
            if item.product_id in ctx.candidate_ids and item.option_id is not None
        }
        native_read.recommendation_evidence = [
            item
            for item in native_read.recommendation_evidence
            if (item.product_id, item.option_id) in allowed_options
        ]
    snapshot = ChatSessionState(
        conversation_id=conversation_id,
        pending_clarification=next_pending,
        memory_epoch=req._memory_epoch,
        memory_generation=req._memory_generation,
        session_id=session_ref.session_id,
        owner=owner,
        owner_kind=owner.split(":", 1)[0],
        token_hash=sha256(token.encode()).hexdigest(),
        result_set_id=session_ref.result_set_id,
        state_version=session_ref.state_version,
        context=canonical,
        native_product_read=native_read,
        evidence_refs=list(evidence_refs.values()),
        created_at=state.created_at if state else now,
        result_created_at=created,
        expires_at=session_ref.expires_at,
        last_request_id=request_id,
        last_fingerprint=fingerprint,
        last_response=response.model_dump(mode="json"),
        last_supervisor=response.supervisor,
        last_tool_result=response.tool_result,
    )
    commit = req._input_guard_pending
    if commit is not None:
        if (
            not isinstance(commit, SessionGuardNormalCommit)
            or commit.action != "ALLOW"
            or commit.source_policy_fingerprint != session_source_policy_fingerprint()
        ):
            raise ApiError(409, "Guard source changed", "guard_request_conflict")
        async with owner_access(owner_id, conversation_id=conversation_id):
            completed = await SessionInputGuardRepository(
                repo.client,
                repo.ttl_seconds,
            ).complete_normal(
                SessionGuardReservation(commit.reference, commit.request),
                repo,
                snapshot,
                state.state_version if state else None,
                action=commit.action,
                contract_version=commit.contract_version,
                expected_safety_fingerprint=commit.safety_fingerprint,
                safety_mutation=commit.safety_mutation,
                execution=commit.execution,
                history_text=(req._input_guard_original or req).message,
            )
        response.guard_context = completed.reference
        response.input_guard = InputGuardMarker(decision=commit.action, context_eligible=True)
        return response
    try:
        async with owner_access(owner_id, conversation_id=conversation_id):
            await repo.commit(snapshot, state.state_version if state else None)
    except ApiError as exc:
        if state and exc.code in {"chat_request_conflict", "chat_session_conflict"}:
            async with owner_access(owner_id, conversation_id=conversation_id):
                winner = await repo.load(owner, ref, conversation_id=conversation_id)
            if winner.last_request_id == request_id and winner.last_fingerprint == fingerprint:
                return cached_session_response(winner)
        if exc.code != "chat_session_unavailable" or state:
            raise
        # A fresh independent answer can survive an outage, but is explicitly not persisted.
        ctx.session = None
        response.session_status = "unavailable"
        response.answer += "\n" + TEXT[req.locale]["session_unavailable"]
        if result is not None:
            result.status = "partial"
            result.conditions.append(
                ConditionCheck(
                    condition="session", verdict="ERROR", reason="chat_session_unavailable"
                )
            )
    return response
