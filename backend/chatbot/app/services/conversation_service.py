"""Coordinate authenticated conversations without holding database locks during chat."""

import asyncio
import base64
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

from sqlalchemy.exc import SQLAlchemyError

from app.clients.catalog_client import UpstreamError
from app.core.config import get_settings
from app.core.db import get_chat_sessionmaker
from app.core.errors import ApiError
from app.repositories.chat_session_repository import get_chat_sessions
from app.repositories.checkpoint_repository import CheckpointRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.memory_repository import MemoryRepository
from app.schemas.chat import BeautyContext, BeautyFilters, ChatRequest, ChatResponse
from app.schemas.consultation_state import (
    MemoryFence,
    NextConversationState,
    StoredConversationContextV2,
)
from app.schemas.conversation import (
    ConversationMetadata,
    CreateConversationRequest,
    UpdateConversationStateRequest,
)
from app.schemas.input_guard_caution import CautionEvidenceReceipt
from app.schemas.memory import ConsultationMemory
from app.schemas.session_input_guard import InputGuardMarker
from app.services.chat_service import ChatService
from app.services.consultation_memory import (
    CONSULTATION_MEMORY_LIMIT,
    capture_prompt_dependencies,
    ignores_memory,
    select_consultation_memories,
    visible_memory_evidence,
)
from app.services.consultation_state_contract import (
    StateContractViolation,
    bind_recommendation_evidence,
    bind_server_context,
    state_writing_enabled,
)
from app.services.conversation_context import (
    apply_state_update,
    display_payload,
    prepare_request,
    public_context,
    read_internal_context,
    restore_response,
    revalidate_request,
    updated_context,
)
from app.services.input_guard_caution_consultation import consult_guard_caution
from app.services.input_guard_caution_replay_service import (
    check_caution_replay,
    revalidate_caution_replay,
)
from app.services.input_guard_caution_service import caution_model_context
from app.services.input_guard_qualification_service import (
    normal_execution_proof,
    prepare_deadline_failure,
    processing_failure_receipt,
    support_only_receipt,
)
from app.services.input_guard_response_service import guard_response
from app.services.input_guard_service import (
    GuardControlRejected,
    GuardInspectionDeadline,
    without_normal_execution,
)
from app.services.memory_registry import (
    REGISTRY_VERSION,
    build_value,
    extract_values,
    is_explicit_request,
    refers_to_prior,
    with_verified_option,
    with_verified_product,
)
from app.services.memory_service import (
    _item,
    create_candidate,
    memory_request_prompt,
    replay_candidate,
)
from app.services.persistent_input_guard_service import (
    PersistentInputGuardAdapter,
    _verified_v2_recommendation_evidence,
    verified_legacy_recommendation_evidence,
)
from app.services.structured_memory_service import enabled as structured_memory_enabled
from app.services.structured_memory_service import issue_group

logger = logging.getLogger(__name__)
_STRUCTURED_MEMORY_REPLY = {
    "ko": (
        "제안에서 선택하고 저장을 확인한 항목만 기억해요. "
        "제안이 보이지 않으면 기억할 내용을 구체적으로 알려주세요."
    ),
    "en": (
        "Only items you select and confirm will be saved. "
        "If no proposal appears, tell me what to remember more specifically."
    ),
    "ja": (
        "提案から選び、保存を確認した項目だけを記憶します。"
        "提案が表示されない場合は、内容を具体的に教えてください。"
    ),
    "zh": "只有选择并确认保存的项目才会被记住。若没有显示提议，请具体说明要记住的内容。",
}

_MEMORY_OUTCOME_REPLIES = {
    "proposed": {
        "ko": "기억 제안에서 저장할 항목을 선택하고 확인해 주세요.",
        "en": "Select and confirm the items to save in the memory proposal.",
        "ja": "記憶の提案から保存する項目を選び、確認してください。",
        "zh": "请在记忆提议中选择并确认要保存的内容。",
    },
    "already_saved": {
        "ko": "이미 저장된 내용이에요. 같은 기억을 다시 추가하지 않았어요.",
        "en": "This is already saved. I did not add the same memory again.",
        "ja": "すでに保存されている内容です。同じ記憶は追加していません。",
        "zh": "这些内容已保存，没有重复添加相同的记忆。",
    },
    "not_proposed": {
        "ko": "저장할 내용을 확인하지 못했어요. 기억할 내용을 구체적으로 알려주세요.",
        "en": "I could not identify what to save. Please specify what you want remembered.",
        "ja": "保存する内容を確認できませんでした。記憶する内容を具体的に教えてください。",
        "zh": "未能确认要保存的内容，请具体说明希望记住什么。",
    },
}


_LIST_TITLE_RULES = (
    ("look", re.compile(r"룩|화장법|メイク方法|妆容|妝容|\bmakeup (?:look|tutorial)\b", re.I)),
    ("ingredient", re.compile(r"성분|향료|成分|香料|\b(?:ingredients?|fragrance)\b", re.I)),
    (
        "product",
        re.compile(
            r"제품|상품|립스틱|립틴트|製品|商品|口红|口紅|\b(?:products?|lipsticks?|lip tint)\b",
            re.I,
        ),
    ),
)
_LIST_PREVIEW_RULES = (
    ("hydration", re.compile(r"보습|촉촉|保湿|保濕|\b(?:moisturi[sz]\w*|hydrati\w*)\b", re.I)),
    (
        "price",
        re.compile(r"가격|예산|만원|価格|予算|价格|價格|预算|\b(?:price|budget|cost)\b", re.I),
    ),
)


def _list_summary(text: str) -> dict[str, str | list[str]]:
    title = next((topic for topic, pattern in _LIST_TITLE_RULES if pattern.search(text)), None)
    topics = [topic for topic, pattern in _LIST_PREVIEW_RULES if pattern.search(text)]
    summary: dict[str, str | list[str]] = {"previewTopics": topics} if title or topics else {}
    if title:
        summary["titleTopic"] = title
    return summary


def _unavailable() -> ApiError:
    return ApiError(503, "Persistent chat is unavailable", "persistence_unavailable")


def _safe_context(raw: dict, epoch: int, versions: dict[str, int]) -> dict:
    context = read_internal_context(raw)
    if context.memory_revocation_epoch != epoch or any(
        versions.get(str(ref.memory_id)) != ref.version for ref in context.memory_refs
    ):
        return {"schemaVersion": context.schema_version, "memoryRevocationEpoch": epoch}
    return raw


def require_persistence() -> None:
    settings = get_settings()
    if not settings.g7_persistence_enabled:
        raise ApiError(503, "Persistent chat is disabled", "persistence_disabled")
    # Until coordinated account deletion is implemented, production and shared envs stay closed.
    if settings.env not in {"local", "test"} or not settings.chat_database_url:
        raise _unavailable()


def _fingerprint(owner_id: str, operation: str, value: dict) -> str:
    encoded = json.dumps(
        {"ownerId": owner_id, "operation": operation, "value": value},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256(encoded.encode("utf-8")).hexdigest()


def _cursor(value: dict) -> str:
    return (
        base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def _decode_cursor(value: str) -> dict:
    try:
        if len(value) > 1024:
            raise ValueError("cursor too large")
        data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        if not isinstance(data, dict):
            raise ValueError("invalid cursor")
        return data
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        raise ApiError(400, "Invalid cursor", "invalid_request") from exc


class ConversationService:
    def __init__(self, chat: ChatService) -> None:
        self.chat = chat

    @staticmethod
    def _sessions():
        require_persistence()
        return get_chat_sessionmaker()

    async def _guard_turn(
        self,
        owner_id,
        request,
        fingerprint,
        *,
        parent_deadline,
        memory_epoch,
        memory_generation,
        memory_enabled,
        raw_context,
        history,
    ):
        guard = self.chat._input_guard
        caution_capability = partial(
            self.chat.supports_guard_caution, request.model_copy(deep=True)
        )
        adapter = PersistentInputGuardAdapter(
            self._sessions(),
            owner_id,
            request,
            fingerprint,
            policy_version=guard.engine.policy_version,
            question_version=guard.engine.question_version,
            parent_deadline=parent_deadline,
            caution_capability=caution_capability,
        )
        source = await adapter.prepare()
        if source.execution_context_unverified:
            adapter = PersistentInputGuardAdapter(
                self._sessions(),
                owner_id,
                request,
                fingerprint,
                policy_version=guard.engine.policy_version,
                question_version=guard.engine.question_version,
                parent_deadline=parent_deadline,
                inspection_only=True,
                caution_capability=caution_capability,
            )
            source = await adapter.prepare()
        if (
            source.memory_epoch != memory_epoch
            or source.memory_generation != memory_generation
            or json.loads(source.context_json)
            != read_internal_context(raw_context).model_dump(
                mode="json",
                exclude_none=True,
            )
            or source.history() != tuple(history)
        ):
            raise GuardControlRejected("Prepared consultation source changed before inspection")
        error, resolution = None, None
        try:
            resolution = await guard.inspect(adapter, parent_deadline=parent_deadline)
        except GuardInspectionDeadline as expired:
            error = expired
            try:
                resolution = await adapter.review_deadline_support(error, candidate=guard.candidate)
            except GuardControlRejected:
                receipt = await prepare_deadline_failure(error, parent_deadline=parent_deadline)
        if resolution is not None:
            resolution = await guard.recheck_caution(resolution, adapter)
        if (
            source.inspection_only
            and resolution is not None
            and resolution.normal_execution_allowed
        ):
            resolution = without_normal_execution(resolution)
        if resolution is not None and resolution.normal_execution_allowed:
            proof = normal_execution_proof(resolution)
            await adapter.begin_normal_execution(proof)
            return None, proof, adapter, resolution
        if resolution is not None:
            receipt = (
                support_only_receipt(
                    resolution,
                    timed_out_at_ms=(int(datetime.now(UTC).timestamp() * 1000) if error else None),
                )
                if resolution.safety_mutation_error
                else resolution.receipt
                if resolution.inspection.qualification is not None
                else processing_failure_receipt(resolution)
            )
        safety_json = (
            resolution.inspection.controls.safety_state_json
            if resolution
            else error.inspection.controls.safety_state_json
        )
        response = guard_response(
            receipt,
            locale=request.locale,
            safety_json=safety_json,
            support_obligations=resolution.support_obligations if resolution else (),
        )
        turn_id = uuid4()
        completion = dict(
            turn_id=turn_id,
            answer=response.answer,
            memory_epoch=memory_epoch,
            memory_generation=memory_generation,
            memory_enabled=memory_enabled,
        )
        if resolution is not None and resolution.safety_mutation_error:
            await adapter.complete_support_only(resolution, deadline_error=error, **completion)
        elif error is not None:
            await adapter.complete_deadline_failure(error, **completion)
        else:
            controls = await adapter.validate_control()
            if (
                controls.binding != receipt.dispatch.binding
                or controls.safety_state_json != resolution.inspection.controls.safety_state_json
                or adapter.dispatch != receipt.dispatch
            ):
                raise GuardControlRejected("Terminal source changed before completion")
            async with asyncio.timeout_at(parent_deadline), self._sessions().begin() as session:
                written = await ConversationRepository(session).finish_guard_reply(
                    owner_id,
                    request.conversation_id,
                    request.request_id,
                    turn_id,
                    1,
                    request.expected_conversation_version,
                    receipt,
                    response.answer,
                    expected_context_fingerprint=controls.binding.context_fingerprint,
                    memory_epoch=memory_epoch,
                    memory_generation=memory_generation,
                    memory_enabled=memory_enabled,
                    safety_mutation=resolution.safety_mutation,
                    safety_batch=resolution.safety_batch,
                )
                if not written:
                    raise ApiError(409, "Request was interrupted", "request_interrupted")
        response.conversation = ConversationMetadata(
            id=request.conversation_id,
            version=request.expected_conversation_version + 1,
            turn_id=turn_id,
            persistence_status="stored",
        )
        return response, None, adapter, resolution

    async def create(self, owner_id: str, body: CreateConversationRequest) -> dict:
        initial_context = None
        needs_option_validation = body.entry.type == "product" and body.entry.option_id
        if needs_option_validation:
            # A committed creation replay does not depend on current Catalog availability.
            async with self._sessions()() as session:
                previous = await ConversationRepository(session).get_creation(
                    owner_id, body.request_id
                )
                needs_option_validation = previous is None
        if needs_option_validation:
            initial_context = await apply_state_update(
                {},
                {},
                UpdateConversationStateRequest(
                    request_id=body.request_id,
                    expected_conversation_version=0,
                    operation="select_product",
                    payload={"productId": body.entry.product_id, "optionId": body.entry.option_id},
                ),
                self.chat,
            )
        fingerprint = _fingerprint(
            owner_id,
            "conversation_create",
            body.entry.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                previous = await repo.get_creation(owner_id, body.request_id)
                if previous:
                    if (
                        previous.operation != "conversation_create"
                        or previous.fingerprint != fingerprint
                    ):
                        raise ApiError(409, "Request ID conflicts", "request_conflict")
                    room = await repo.get(owner_id, previous.result_resource_id)
                    if room is None:
                        raise ApiError(410, "Conversation was deleted", "conversation_deleted")
                else:
                    room = await repo.create(
                        owner_id,
                        uuid4(),
                        uuid4(),
                        body.entry.model_dump(mode="json", by_alias=True, exclude_none=True),
                    )
                    if room is None:
                        raise ApiError(403, "Account is unavailable", "account_unavailable")
                    if initial_context is not None:
                        room.context_json = initial_context
                    if state_writing_enabled(get_settings()):
                        context = StoredConversationContextV2.model_validate(
                            {
                                **(room.context_json or {}),
                                "schemaVersion": 2,
                            }
                        )
                        memory_repo = MemoryRepository(session)
                        context.memory_revocation_epoch = await memory_repo.owner_epoch(owner_id)
                        if context.style or context.product and context.product.selected_product_id:
                            context.selection_revision = 1
                        room.context_json = context.model_dump(
                            mode="json",
                            by_alias=True,
                            exclude_none=True,
                        )
                    await repo.record_creation(owner_id, body.request_id, fingerprint, room.id)
                return {
                    "conversationId": str(room.id),
                    "conversationVersion": 0,
                    "subject": room.subject_json,
                    "createdAt": room.created_at,
                }
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc

    async def list(self, owner_id: str, limit: int, cursor: str | None) -> dict:
        before = None
        if cursor:
            data = _decode_cursor(cursor)
            try:
                before = (datetime.fromisoformat(data["updatedAt"]), UUID(data["id"]))
                if before[0].tzinfo is None:
                    raise ValueError("missing timezone")
            except (KeyError, TypeError, ValueError) as exc:
                raise ApiError(400, "Invalid cursor", "invalid_request") from exc
        try:
            async with self._sessions()() as session:
                repo = ConversationRepository(session)
                rows = await repo.list_page(owner_id, limit + 1, before)
                more = len(rows) > limit
                rows = rows[:limit]
                first_messages = await repo.first_user_messages(
                    owner_id, [row.id for row in rows if row.subject_json.get("type") == "general"]
                )
                next_cursor = (
                    _cursor({"updatedAt": rows[-1].updated_at.isoformat(), "id": str(rows[-1].id)})
                    if more
                    else None
                )
                conversations = []
                for row in rows:
                    item = {
                        "conversationId": str(row.id),
                        "conversationVersion": row.conversation_version,
                        "subject": row.subject_json,
                        "createdAt": row.created_at,
                        "updatedAt": row.updated_at,
                    }
                    summary = _list_summary(first_messages.get(row.id, ""))
                    if summary:
                        item["listSummary"] = summary
                    conversations.append(item)
                return {"conversations": conversations, "nextCursor": next_cursor}
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc

    async def detail(
        self, owner_id: str, conversation_id: UUID, limit: int = 50, before: int | None = None
    ) -> dict:
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                room = await repo.get(owner_id, conversation_id)
                if room is None:
                    raise ApiError(404, "Conversation not found", "not_found")
                rows = await repo.message_page(owner_id, conversation_id, limit + 1, before)
                memory_repo = MemoryRepository(session)
                epoch = await memory_repo.owner_epoch(owner_id)
                versions, _, _ = await memory_repo.memory_fence(owner_id)
                if (
                    not get_settings().g7_memory_enabled
                    or not await memory_repo.personalization_enabled(owner_id)
                ):
                    versions = {}
                safe_context = _safe_context(dict(room.context_json), epoch, versions)
                more = len(rows) > limit
                rows = rows[:limit]
                next_cursor = rows[-1].sequence if more else None
                return {
                    "conversationId": str(room.id),
                    "conversationVersion": room.conversation_version,
                    "subject": room.subject_json,
                    "context": public_context(safe_context),
                    "messages": [
                        {
                            "id": str(row.id),
                            "role": row.role,
                            "text": row.text,
                            "displayPayload": visible_memory_evidence(
                                {
                                    key: value
                                    for key, value in row.display_payload.items()
                                    if key != "cautionEvidence"
                                },
                                versions,
                            ),
                            "createdAt": row.created_at,
                        }
                        for row in reversed(rows)
                    ],
                    "nextMessageCursor": next_cursor,
                    "restoreStatus": "needs_revalidation" if safe_context else "ready",
                }
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc

    @staticmethod
    def _request_fingerprint(
        owner_id: str,
        request: ChatRequest,
        *,
        legacy: bool = False,
        legacy_without_clarification: bool = False,
    ) -> str:
        fields = {
            "conversationId": str(request.conversation_id),
            "message": request.message,
            "locale": request.locale,
            "requestType": request.request_type,
            "expectedConversationVersion": request.expected_conversation_version,
            "skin": request.skin.model_dump(mode="json", by_alias=True) if request.skin else None,
            "styleSearch": request.style_search,
            "generalMakeup": request.general_makeup,
        }
        if request.clarification_id is not None and not legacy_without_clarification:
            fields["clarificationId"] = str(request.clarification_id)
        if request.style_search and not legacy:
            if request.excluded_style:
                fields["excludedStyle"] = request.excluded_style.model_dump(
                    mode="json", by_alias=True
                )
            if request.previous_style_candidates:
                fields["hasPreviousStyleCandidates"] = True
            if request.previous_style_selection:
                fields["hasPreviousStyleSelection"] = True
            if request.style_compare:
                fields["styleCompare"] = True
        return _fingerprint(owner_id, "chat", fields)

    @staticmethod
    async def _result(
        repo: ConversationRepository, owner_id: str, conversation_id: UUID, turn
    ) -> ChatResponse:
        if not turn.response_message_id or turn.committed_version is None or not turn.turn_id:
            raise _unavailable()
        execution, terminal = None, None
        try:
            if (
                getattr(turn, "guard_contract_version", 0) == 4
                and (turn.result_payload or {}).get("kind") == "INPUT_GUARD_EXECUTED"
            ):
                execution = await repo.get_execution_result(
                    owner_id,
                    conversation_id,
                    turn.request_id,
                )
                if execution is None:
                    raise _unavailable()
            elif getattr(turn, "guard_contract_version", 0):
                stored = await repo.get_guard_result(
                    owner_id,
                    conversation_id,
                    turn.request_id,
                    input_fingerprint=turn.fingerprint,
                )
                if stored is None:
                    raise _unavailable()
                terminal = stored[0]
        except (ValueError, TypeError) as exc:
            raise _unavailable() from exc
        row = await repo.response_message(owner_id, conversation_id, turn.response_message_id)
        if row is None:
            raise _unavailable()
        payload = dict(row.display_payload)
        evidence = payload.pop("cautionEvidence", None)
        if "appliedMemories" in payload:
            memory_repo = MemoryRepository(repo.session)
            versions = {}
            if get_settings().g7_memory_enabled and await memory_repo.personalization_enabled(
                owner_id
            ):
                versions, _, _ = await memory_repo.memory_fence(owner_id)
            payload = visible_memory_evidence(payload, versions)
        try:
            response = restore_response(row.text, payload)
            if evidence is not None:
                response._caution_evidence = CautionEvidenceReceipt.model_validate(evidence)
        except ValueError as exc:
            raise _unavailable() from exc
        response.conversation = ConversationMetadata(
            id=conversation_id,
            version=turn.committed_version,
            turn_id=turn.turn_id,
            persistence_status="stored",
        )
        if execution is not None:
            response.input_guard = InputGuardMarker(
                decision=execution.decision,
                context_eligible=True,
            )
            if execution.decision == "ALLOW_WITH_CAUTION":
                try:
                    check_caution_replay(
                        response,
                        execution.binding,
                        execution.input_text_fingerprint,
                    )
                except (ValueError, TypeError) as exc:
                    raise _unavailable() from exc
                response._caution_execution = execution
                return response
        elif terminal is not None:
            response.input_guard = InputGuardMarker(
                decision=terminal.decision,
                context_eligible=False,
            )
            return response
        response.memory_proposal = await replay_candidate(
            repo.session, owner_id, conversation_id, turn.request_id
        )
        return response

    async def _revalidate_cached_caution(self, response, owner_id, conversation_id, request_id):
        proof = response._caution_execution
        if proof is None:
            return response
        # Source HTTP runs outside a PostgreSQL transaction; then recheck ownership and the turn.
        await revalidate_caution_replay(response, proof.binding, proof.input_text_fingerprint)
        async with self._sessions().begin() as session:
            repo = ConversationRepository(session)
            if not await repo.ensure_active_owner(owner_id) or not await repo.get(
                owner_id, conversation_id
            ):
                raise _unavailable()
            turn = await repo.get_turn(owner_id, request_id)
            if (
                turn is None
                or turn.status != "COMMITTED"
                or turn.conversation_id != conversation_id
            ):
                raise _unavailable()
            current = await self._result(repo, owner_id, conversation_id, turn)
            if (
                current._caution_execution != proof
                or current._caution_evidence != response._caution_evidence
                or current.answer != response.answer
                or current.knowledge != response.knowledge
            ):
                raise _unavailable()
            return current

    async def answer(self, owner_id: str, principal_key: str, request: ChatRequest) -> ChatResponse:
        room_id, request_id, version = (
            request.conversation_id,
            request.request_id,
            request.expected_conversation_version,
        )
        if room_id is None or request_id is None or version is None:
            raise ApiError(400, "Invalid request", "invalid_request")
        cached_response = None
        fingerprint = self._request_fingerprint(owner_id, request)
        settings = get_settings()
        lease_seconds = max(20.0, settings.llm_timeout_seconds * 2)
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                room = await repo.get(owner_id, room_id)
                if room is None:
                    raise ApiError(404, "Conversation not found", "not_found")
                await repo.expire_room_turns(owner_id, room_id)
                previous = await repo.get_creation(owner_id, request_id)
                if previous:
                    accepted_fingerprints = {fingerprint}
                    if previous.fingerprint_schema == 1:
                        accepted_fingerprints = {
                            self._request_fingerprint(owner_id, request, legacy=True),
                            self._request_fingerprint(
                                owner_id, request, legacy=True, legacy_without_clarification=True
                            ),
                        }
                    if (
                        previous.operation != "chat"
                        or previous.conversation_id != room_id
                        or previous.fingerprint not in accepted_fingerprints
                    ):
                        raise ApiError(409, "Request ID conflicts", "request_conflict")
                    if previous.status == "COMMITTED":
                        cached_response = await self._result(repo, owner_id, room_id, previous)
                    if previous.status == "IN_PROGRESS" and await repo.expire_turn(
                        owner_id, request_id
                    ):
                        # Commit interruption before asking for an explicit retry.
                        previous.status = "INTERRUPTED"
                    status = previous.status
                else:
                    status = None
                if status is None:
                    if room.conversation_version != version:
                        raise ApiError(409, "Conversation version changed", "conversation_conflict")
                    lease = datetime.now(UTC) + timedelta(seconds=lease_seconds)
                    if not await repo.reserve_turn(
                        owner_id, room_id, request_id, fingerprint, version, lease
                    ):
                        raise ApiError(409, "Conversation is busy", "conversation_busy")
                    messages = await repo.recent_messages(owner_id, room_id)
                    memory_repo = MemoryRepository(session)
                    memory_epoch = await memory_repo.owner_epoch(owner_id)
                    global_memory_enabled = settings.g7_memory_enabled
                    memory_enabled = (
                        global_memory_enabled
                        and await memory_repo.personalization_enabled(owner_id)
                    )
                    structured = (
                        memory_enabled
                        and request.structured_memory
                        and structured_memory_enabled()
                        and (
                            room.subject_json.get("type") == "general"
                            or (
                                room.subject_json.get("type") == "product"
                                and room.context_json.get("product", {}).get("selectedOptionId")
                                and is_explicit_request(request.message)
                            )
                        )
                        and request.request_type in {"chat", "beauty_consultation"}
                    )
                    memory_generation = await memory_repo.generation(owner_id, memory_enabled)
                    versions, removed_sources, cutoffs = await memory_repo.memory_fence(owner_id)
                    memory_opt_out = structured and ignores_memory(request.message)
                    if not memory_enabled or memory_opt_out:
                        versions = {}
                    raw_context = _safe_context(dict(room.context_json), memory_epoch, versions)
                    prepared = prepare_request(
                        request,
                        raw_context,
                        messages,
                        versions,
                        removed_sources,
                        cutoffs.get(str(room_id)),
                    )
                    memories = []
                    owned_look_read = (
                        memory_enabled
                        and request.structured_memory
                        and structured_memory_enabled()
                        and room.subject_json.get("type") in {"general", "look"}
                        and (
                            request.request_type == "style_consultation"
                            or (
                                request.request_type in {"chat", "beauty_consultation"}
                                and prepared._consultation_parent is not None
                                and any(
                                    task.goal == "owned_look"
                                    and task.status not in {"cancelled", "superseded"}
                                    for task in prepared._consultation_parent.tasks
                                )
                            )
                        )
                        and settings.g8_enabled
                        and prepared.style_context is not None
                        and not (
                            prepared.ar_context or prepared.screen_context or prepared.style_search
                        )
                        and not is_explicit_request(request.message)
                    )
                    # Read-only N02 eligibility does not enable structured memory writes.
                    if structured or owned_look_read:
                        prepared._consultation_memories = ()
                        if not ignores_memory(request.message) and not is_explicit_request(
                            request.message
                        ):
                            try:
                                async with session.begin_nested():
                                    prepared._consultation_memories = select_consultation_memories(
                                        prepared, await memory_repo.consultation_rows(owner_id)
                                    )
                            except (SQLAlchemyError, OSError):
                                logger.warning("Consultation memory candidates are unavailable")
                    elif memory_enabled:
                        memories = (await memory_repo.list(owner_id))[:CONSULTATION_MEMORY_LIMIT]
                    prepared._consented_memories = [_item(item).value for item in memories]
                    prepared._memory_epoch = memory_epoch
                    prepared._memory_generation = memory_generation
                    memory_refs = [
                        {"memoryId": str(item.id), "version": item.version} for item in memories
                    ]
                    incoming_session = (
                        request.chat_context.session if request.chat_context else None
                    )
                    if (
                        incoming_session
                        and not memory_opt_out
                        and request.locale == "ko"
                        and request.request_type in {"chat", "beauty_consultation"}
                        and settings.g1_supervisor_enabled
                        and getattr(self.chat, "_sessions", None) is not None
                        and prepared.style_context is None
                    ):
                        if prepared.chat_context is None:
                            prepared.chat_context = BeautyContext(
                                issued_at=0, filters=BeautyFilters()
                            )
                        prepared.chat_context.session = incoming_session
                        prepared.clarification_id = request.clarification_id
                    execution = SimpleNamespace(
                        thread_id=room.thread_id,
                        conversation_id=room_id,
                        owner_id=owner_id,
                        request_id=request_id,
                        checkpoint_id=None,
                    )
                    prepared._g7_execution = execution
                    if (
                        room.context_json.get("schemaVersion", 1) == 1
                        and getattr(self.chat, "_input_guard", None) is not None
                    ):
                        prepared._legacy_recommendation_evidence = (
                            await verified_legacy_recommendation_evidence(
                                repo,
                                room,
                                SimpleNamespace(owner_id=owner_id),
                                raw_context,
                                messages,
                                {item.id for item in prepared.recent_messages},
                                request_id,
                            )
                        )
                    if room.context_json.get("schemaVersion", 1) == 2:
                        try:
                            prepared._server_consultation_state = bind_server_context(
                                raw_context,
                                prepared,
                                owner_id,
                                version,
                                MemoryFence(
                                    epoch=memory_epoch,
                                    versions=versions,
                                    generation=memory_generation,
                                ),
                                empty_restart=room.context_json.get("schemaVersion", 1) == 2,
                            )
                            if getattr(self.chat, "_input_guard", None) is not None:
                                evidence = await _verified_v2_recommendation_evidence(
                                    repo,
                                    room,
                                    SimpleNamespace(
                                        owner_id=owner_id, revocation_epoch=memory_epoch
                                    ),
                                    raw_context,
                                    versions,
                                    messages,
                                    {item.id for item in prepared.recent_messages},
                                )
                                if evidence is not None:
                                    prepared._server_consultation_state = (
                                        bind_recommendation_evidence(
                                            prepared._server_consultation_state, evidence
                                        )
                                    )
                        except StateContractViolation as exc:
                            raise ApiError(
                                409,
                                "Stored context requires revalidation",
                                "consultation_state_transition_required",
                            ) from exc
            if cached_response is not None:
                return await self._revalidate_cached_caution(
                    cached_response, owner_id, room_id, request_id
                )
            if status is not None:
                raise ApiError(
                    409,
                    "Request is not available for automatic replay",
                    "request_in_progress" if status == "IN_PROGRESS" else "request_interrupted",
                )
        except (SQLAlchemyError, OSError, ValueError) as exc:
            raise _unavailable() from exc

        stop = asyncio.Event()

        async def check_active():
            async with self._sessions().begin() as session:
                active = await ConversationRepository(session).execution_active(
                    owner_id, room_id, request_id, version
                )
            if not active:
                raise ApiError(409, "Request was interrupted", "request_interrupted")

        execution.check_active = check_active

        async def resolve_memory_needs(keys):
            if (
                not keys
                or len(set(keys)) != len(keys)
                or not set(keys) <= {"skin.type", "makeup.color", "inventory.product"}
                or not memory_enabled
                or not prepared.structured_memory
                or not structured_memory_enabled()
                or not state_writing_enabled(get_settings())
                or room.subject_json.get("type") not in {"general", "look"}
                or room.subject_json.get("type") == "look"
                and set(keys) != {"inventory.product"}
                or prepared.ar_context is not None
                or prepared.request_type == "ar_command"
                or ignores_memory(prepared.message)
            ):
                raise ApiError(409, "Memory is unavailable for this task", "memory_disabled")
            await check_active()
            async with self._sessions().begin() as session:
                repo = MemoryRepository(session)
                if (
                    not await repo.personalization_enabled(owner_id)
                    or await repo.owner_epoch(owner_id) != memory_epoch
                    or await repo.generation(owner_id, True) != memory_generation
                ):
                    raise ApiError(409, "Memory context changed", "request_interrupted")
                selected = []
                for row in await repo.consultation_rows(owner_id):
                    if (
                        row.schema_version != 2
                        or row.registry_version != REGISTRY_VERSION
                        or row.semantic_key not in keys
                        or row.kind
                        != {
                            "skin.type": "profile",
                            "makeup.color": "preference",
                            "inventory.product": "owned_product",
                        }.get(
                            row.semantic_key,
                        )
                        or row.confirmed_at is None
                        or (row.applicability_json or {}).get("context") is not None
                    ):
                        continue
                    try:
                        value = build_value(row.semantic_key, row.value_json, prepared.locale)
                    except (ValueError, TypeError, KeyError):
                        continue
                    selected.append(ConsultationMemory(row.id, row.version, structured=value))
                if len(selected) > CONSULTATION_MEMORY_LIMIT:
                    raise ApiError(503, "Memory selection limit exceeded", "memory_unavailable")
            await check_active()
            execution.semantic_memory_read = True
            return tuple(selected)

        if prepared._server_consultation_state is not None:
            execution.resolve_memory_needs = resolve_memory_needs
        heartbeat = asyncio.create_task(
            self._heartbeat(owner_id, room_id, request_id, 1, lease_seconds, stop)
        )
        try:
            await check_active()
            guard_proof = guard_adapter = guard_resolution = None
            deadline = None
            guard = getattr(self.chat, "_input_guard", None)
            if guard is not None:
                deadline = asyncio.get_running_loop().time() + min(
                    lease_seconds, guard.parent_seconds
                )
                response, guard_proof, guard_adapter, guard_resolution = await self._guard_turn(
                    owner_id,
                    request,
                    fingerprint,
                    parent_deadline=deadline,
                    memory_epoch=memory_epoch,
                    memory_generation=memory_generation,
                    memory_enabled=memory_enabled,
                    raw_context=raw_context,
                    history=prepared.recent_messages,
                )
                if response is not None:
                    return response
            async with asyncio.timeout_at(deadline):
                await revalidate_request(self.chat, prepared)
                with capture_prompt_dependencies() as model_dependencies:
                    if guard_proof is None:
                        response = await self.chat.answer(prepared, principal_key)
                    elif guard_proof.decision == "ALLOW_WITH_CAUTION":
                        with caution_model_context(guard_proof, prepared, owner_id):
                            response = await consult_guard_caution(
                                prepared,
                                request_id,
                                deadline,
                                guard_adapter.validate_control,
                                product_model=getattr(self.chat, "_llm", None),
                                catalog=getattr(self.chat, "_catalog", None),
                            )
                    else:
                        response = await self.chat._answer_consultation(prepared, principal_key)
            await check_active()
            if structured or owned_look_read or getattr(execution, "semantic_memory_read", False):
                selected_versions = {
                    entry.id: entry.version for entry in prepared._consultation_memories or ()
                }
                response.applied_memories = [
                    item
                    for item in response.applied_memories
                    if selected_versions.get(item.memory_id) == item.version
                ]
                dependencies = dict(model_dependencies)
                dependencies.update(
                    {str(item.memory_id): item.version for item in response.applied_memories}
                )
                memory_refs = [
                    {"memoryId": memory_id, "version": stamp}
                    for memory_id, stamp in dependencies.items()
                ]
            memory_candidates_allowed = guard_proof is None or guard_proof.decision == "ALLOW"
            explicit_memory = (
                memory_candidates_allowed and structured and is_explicit_request(request.message)
            )
            drafts = extract_values(request.message, request.locale) if explicit_memory else []
            previous_source = explicit_memory and refers_to_prior(request.message)
            catalog = getattr(self.chat, "_catalog", None)
            selected = prepared.chat_context.selected_product_id if prepared.chat_context else None
            if catalog and selected and any(draft.key == "inventory.product" for draft in drafts):
                try:
                    product = await catalog.get_product(selected)
                    option_id = prepared.chat_context.selected_option_id
                    option = (
                        await catalog.get_product_option(selected, option_id) if option_id else None
                    )
                except UpstreamError:
                    product = None
                    option = None
                if product and product.id == selected:
                    drafts = [
                        (
                            with_verified_option(draft, product, option, request.locale)
                            if prepared.chat_context.selected_option_id
                            else with_verified_product(draft, product, request.locale)
                        )
                        if draft.key == "inventory.product"
                        else draft
                        for draft in drafts
                    ]
            memory_scope_partial = False
            if room.subject_json.get("type") == "product":
                # Product entry may propose only its verified sale option, on explicit request.
                # It does not gain automatic consultation-memory consumption or AR permission.
                scoped_drafts = [
                    d for d in drafts if d.key == "inventory.product" and d.value.get("optionId")
                ]
                memory_scope_partial = len(scoped_drafts) != len(drafts)
                drafts = scoped_drafts
                previous_source = False
            if structured:
                if explicit_memory:
                    response.answer = _STRUCTURED_MEMORY_REPLY[request.locale]
            elif (
                memory_candidates_allowed
                and memory_enabled
                and (prompt := memory_request_prompt(request.message, request.locale))
            ):
                response.answer = prompt
            candidate = response._next_consultation_state
            if candidate is not None and (
                not isinstance(candidate, NextConversationState)
                or (
                    candidate.owner_id,
                    candidate.conversation_id,
                    candidate.request_id,
                    candidate.base_version,
                )
                != (owner_id, room_id, request_id, version)
            ):
                raise ApiError(409, "Request was interrupted", "request_interrupted")
            try:
                context = updated_context(raw_context, response)
            except StateContractViolation as exc:
                raise ApiError(409, "Request was interrupted", "request_interrupted") from exc
            prior_refs = context.get("memoryRefs", [])
            if candidate is not None:
                # Retained private task inputs also fence replayed message history.
                memory_refs = [*memory_refs, *prior_refs]
            combined = {
                (ref["memoryId"], ref["version"]): ref for ref in [*prior_refs, *memory_refs]
            }
            if len(combined) > 100:
                context = {
                    "schemaVersion": context.get("schemaVersion", 1),
                    "memoryRevocationEpoch": memory_epoch,
                }
                combined = {(ref["memoryId"], ref["version"]): ref for ref in memory_refs}
            context["memoryRevocationEpoch"] = memory_epoch
            context["memoryRefs"] = list(combined.values())
            display = display_payload(
                response, guard_decision=guard_proof.decision if guard_proof else None
            )
            # Ensure the stored, token-free reply can be replayed before committing it.
            restore_response(response.answer, display)
            if response._caution_evidence is not None:
                display["cautionEvidence"] = response._caution_evidence.model_dump(mode="json")
            if guard_adapter is not None:
                await guard_adapter.validate_control()
            turn_id = (
                prepared._server_consultation_state.turn_id if candidate is not None else uuid4()
            )
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if get_settings().g7_memory_enabled != global_memory_enabled:
                    raise ApiError(409, "Memory context changed", "request_interrupted")
                written = await repo.finish_reply(
                    owner_id,
                    room_id,
                    request_id,
                    turn_id,
                    1,
                    version,
                    context,
                    request.message,
                    response.answer,
                    display,
                    execution.checkpoint_id,
                    memory_epoch,
                    memory_refs,
                    memory_generation,
                    memory_enabled,
                    **(
                        {
                            "execution_proof": guard_proof,
                            "expected_context_fingerprint": guard_proof.binding.context_fingerprint,
                            "safety_mutation": guard_resolution.safety_mutation,
                        }
                        if guard_proof is not None
                        else {}
                    ),
                )
                if not written:
                    raise ApiError(409, "Request was interrupted", "request_interrupted")
                if memory_candidates_allowed and structured:
                    proposal_outcome = None
                    if structured_memory_enabled() and (drafts or previous_source):
                        try:
                            async with session.begin_nested():
                                proposal_outcome = await issue_group(
                                    session,
                                    owner_id,
                                    room_id,
                                    request_id,
                                    request.locale,
                                    drafts,
                                    previous_source,
                                )
                        except (SQLAlchemyError, ValueError):
                            # A proposal failure leaves the completed consultation intact.
                            proposal_outcome = None
                            logger.warning("Structured memory proposal could not be issued")
                    elif structured_memory_enabled() and explicit_memory:
                        proposal_outcome = "not_proposed"
                    if proposal_outcome == "already_saved" and memory_scope_partial:
                        proposal_outcome = "not_proposed"
                    if proposal_outcome in _MEMORY_OUTCOME_REPLIES:
                        answer = _MEMORY_OUTCOME_REPLIES[proposal_outcome][request.locale]
                        if not await repo.finalize_reply_text(
                            owner_id,
                            room_id,
                            request_id,
                            turn_id,
                            version + 1,
                            answer,
                        ):
                            raise ApiError(409, "Request was interrupted", "request_interrupted")
                        response.answer = answer
                elif memory_candidates_allowed and memory_enabled and not owned_look_read:
                    response.memory_proposal = await create_candidate(
                        session, owner_id, room_id, request_id, memory_epoch, request.message
                    )
            if guard_proof is not None:
                response.input_guard = InputGuardMarker(
                    decision=guard_proof.decision, context_eligible=True
                )
            response.conversation = ConversationMetadata(
                id=room_id, version=version + 1, turn_id=turn_id, persistence_status="stored"
            )
            return response
        except asyncio.CancelledError:
            await asyncio.shield(self._interrupt(owner_id, request_id, 1))
            raise
        except Exception as exc:
            await self._interrupt(owner_id, request_id, 1)
            if isinstance(exc, ApiError):
                raise
            raise _unavailable() from exc
        finally:
            stop.set()
            await heartbeat

    async def _interrupt(self, owner_id: str, request_id: UUID, attempt: int) -> None:
        try:
            async with self._sessions().begin() as session:
                await ConversationRepository(session).interrupt_turn(owner_id, request_id, attempt)
        except (SQLAlchemyError, OSError, ApiError):
            # Lease expiry still makes an unconfirmed execution non-replayable.
            pass

    async def _heartbeat(
        self,
        owner_id: str,
        room_id: UUID,
        request_id: UUID,
        attempt: int,
        lease_seconds: float,
        stop: asyncio.Event,
    ) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=lease_seconds / 3)
                return
            except TimeoutError:
                pass
            try:
                async with self._sessions().begin() as session:
                    ok = await ConversationRepository(session).renew_turn(
                        owner_id,
                        room_id,
                        request_id,
                        attempt,
                        datetime.now(UTC) + timedelta(seconds=lease_seconds),
                    )
                if not ok:
                    return
            except (SQLAlchemyError, OSError, ApiError):
                return

    async def cancel_request(self, owner_id: str, conversation_id: UUID, request_id: UUID) -> dict:
        try:
            async with self._sessions().begin() as session:
                result = await ConversationRepository(session).cancel_turn(
                    owner_id, conversation_id, request_id
                )
                if result is None:
                    raise ApiError(404, "Request not found", "not_found")
                return result
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc

    async def request_status(self, owner_id: str, conversation_id: UUID, request_id: UUID) -> dict:
        response = None
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                if not await repo.get(owner_id, conversation_id):
                    raise ApiError(404, "Conversation not found", "not_found")
                turn = await repo.get_turn(owner_id, request_id)
                if not turn or turn.conversation_id != conversation_id:
                    raise ApiError(404, "Request not found", "not_found")
                if turn.status == "IN_PROGRESS" and await repo.expire_turn(owner_id, request_id):
                    turn.status = "INTERRUPTED"
                result = {"requestId": str(request_id), "status": turn.status}
                if turn.status == "COMMITTED":
                    if turn.operation == "state_update":
                        result["response"] = await self._checked_state_result(
                            session, owner_id, conversation_id, turn
                        )
                    else:
                        response = await self._result(repo, owner_id, conversation_id, turn)
            if response is not None:
                response = await self._revalidate_cached_caution(
                    response, owner_id, conversation_id, request_id
                )
                result["response"] = response.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                )
            return result
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc

    @staticmethod
    def _state_result(conversation_id: UUID, turn) -> dict:
        payload = turn.result_payload
        if (
            not isinstance(payload, dict)
            or set(payload) != {"conversationId", "conversationVersion", "context"}
            or payload["conversationId"] != str(conversation_id)
            or type(payload["conversationVersion"]) is not int
            or payload["conversationVersion"] != turn.committed_version
            or turn.result_resource_id != conversation_id
            or turn.result_version != turn.committed_version
        ):
            raise _unavailable()
        try:
            read_internal_context(payload["context"])
        except (ValueError, TypeError) as exc:
            raise _unavailable() from exc
        return payload

    async def _checked_state_result(self, session, owner_id, conversation_id, turn) -> dict:
        payload = self._state_result(conversation_id, turn)
        repo = MemoryRepository(session)
        epoch = await repo.owner_epoch(owner_id)
        versions, _, _ = await repo.memory_fence(owner_id)
        if not get_settings().g7_memory_enabled or not await repo.personalization_enabled(owner_id):
            versions = {}
        if _safe_context(payload["context"], epoch, versions) != payload["context"]:
            raise ApiError(409, "Memory context changed", "memory_context_changed")
        return {**payload, "context": public_context(payload["context"])}

    async def update_state(
        self, owner_id: str, conversation_id: UUID, body: UpdateConversationStateRequest
    ) -> dict:
        fingerprint = _fingerprint(
            owner_id,
            "state_update",
            {
                "conversationId": str(conversation_id),
                "expectedConversationVersion": body.expected_conversation_version,
                "operation": body.operation,
                "payload": body.payload,
            },
        )
        lease_seconds = max(20.0, get_settings().llm_timeout_seconds * 2)
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                room = await repo.get(owner_id, conversation_id)
                if room is None:
                    raise ApiError(404, "Conversation not found", "not_found")
                await repo.expire_room_turns(owner_id, conversation_id)
                previous = await repo.get_creation(owner_id, body.request_id)
                if previous:
                    if (
                        previous.operation != "state_update"
                        or previous.conversation_id != conversation_id
                        or previous.fingerprint != fingerprint
                    ):
                        raise ApiError(409, "Request ID conflicts", "request_conflict")
                    if previous.status == "COMMITTED":
                        return await self._checked_state_result(
                            session, owner_id, conversation_id, previous
                        )
                    status = previous.status
                else:
                    status = None
                if status is None:
                    if room.context_json.get("schemaVersion", 1) == 2 and not state_writing_enabled(
                        get_settings()
                    ):
                        raise ApiError(
                            409,
                            "Stored context requires revalidation",
                            "consultation_state_transition_required",
                        )
                    if room.conversation_version != body.expected_conversation_version:
                        raise ApiError(409, "Conversation version changed", "conversation_conflict")
                    if body.expected_conversation_version >= 2**53 - 1:
                        raise ApiError(
                            409, "Conversation version exhausted", "conversation_conflict"
                        )
                    lease = datetime.now(UTC) + timedelta(seconds=lease_seconds)
                    reserved = await repo.reserve_turn(
                        owner_id,
                        conversation_id,
                        body.request_id,
                        fingerprint,
                        body.expected_conversation_version,
                        lease,
                        operation="state_update",
                    )
                    if not reserved:
                        raise ApiError(409, "Conversation is busy", "conversation_busy")
                    memory_repo = MemoryRepository(session)
                    memory_epoch = await memory_repo.owner_epoch(owner_id)
                    global_memory_enabled = get_settings().g7_memory_enabled
                    memory_enabled = (
                        global_memory_enabled
                        and await memory_repo.personalization_enabled(owner_id)
                    )
                    memory_generation = await memory_repo.generation(owner_id, memory_enabled)
                    versions, _, _ = await memory_repo.memory_fence(owner_id)
                    if not memory_enabled:
                        versions = {}
                    raw_context = _safe_context(dict(room.context_json), memory_epoch, versions)
                    subject = dict(room.subject_json)
            if status is not None:
                code = {"IN_PROGRESS": "request_in_progress", "FAILED": "request_failed"}.get(
                    status, "request_interrupted"
                )
                raise ApiError(409, "Request is not available for automatic replay", code)
        except (SQLAlchemyError, OSError, ValueError) as exc:
            raise _unavailable() from exc

        stop = asyncio.Event()
        heartbeat = asyncio.create_task(
            self._heartbeat(owner_id, conversation_id, body.request_id, 1, lease_seconds, stop)
        )
        try:
            context = await apply_state_update(raw_context, subject, body, self.chat)
            async with self._sessions().begin() as session:
                if get_settings().g7_memory_enabled != global_memory_enabled:
                    raise ApiError(409, "Memory context changed", "request_interrupted")
                snapshot = await ConversationRepository(session).finish_state_update(
                    owner_id,
                    conversation_id,
                    body.request_id,
                    1,
                    body.expected_conversation_version,
                    context,
                    memory_epoch,
                    memory_generation,
                    memory_enabled,
                )
                if snapshot is None:
                    raise ApiError(409, "Request was interrupted", "request_interrupted")
            return {**snapshot, "context": public_context(snapshot["context"])}
        except asyncio.CancelledError:
            await asyncio.shield(self._interrupt(owner_id, body.request_id, 1))
            raise
        except ApiError as exc:
            if exc.code == "request_interrupted":
                await self._interrupt(owner_id, body.request_id, 1)
            else:
                await self._fail(owner_id, body.request_id, 1, exc.code or "state_update_failed")
            raise
        except Exception as exc:
            await self._interrupt(owner_id, body.request_id, 1)
            raise _unavailable() from exc
        finally:
            stop.set()
            await heartbeat

    async def _fail(self, owner_id: str, request_id: UUID, attempt: int, code: str) -> None:
        try:
            async with self._sessions().begin() as session:
                await ConversationRepository(session).fail_turn(owner_id, request_id, attempt, code)
        except (SQLAlchemyError, OSError, ApiError):
            pass

    async def delete(self, owner_id: str, conversation_id: UUID) -> None:
        try:
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.ensure_active_owner(owner_id):
                    raise ApiError(403, "Account is unavailable", "account_unavailable")
                room = await repo.get(owner_id, conversation_id)
                if room:
                    thread_id = room.thread_id
                    await repo.mark_deleted(owner_id, conversation_id)
                else:
                    thread_id = await repo.deleting_thread(owner_id, conversation_id)
                if thread_id is None:
                    if await repo.room_deletion_completed(owner_id, conversation_id):
                        return
                    raise ApiError(404, "Conversation not found", "not_found")
                request_ids = await repo.room_chat_request_ids(owner_id, conversation_id)
            try:
                await CheckpointRepository(get_settings().chat_database_url).delete_thread(
                    thread_id
                )
                if request_ids:
                    sessions = getattr(self.chat, "_sessions", None) or get_chat_sessions()
                    await sessions.delete_room(owner_id, conversation_id, request_ids)
            except Exception as exc:
                raise ApiError(
                    503, "Conversation deletion is incomplete", "deletion_incomplete"
                ) from exc
            async with self._sessions().begin() as session:
                repo = ConversationRepository(session)
                if not await repo.purge_deleted(
                    owner_id, conversation_id
                ) and not await repo.room_deletion_completed(owner_id, conversation_id):
                    raise ApiError(
                        503, "Conversation deletion is incomplete", "deletion_incomplete"
                    )
        except (SQLAlchemyError, OSError) as exc:
            raise _unavailable() from exc
