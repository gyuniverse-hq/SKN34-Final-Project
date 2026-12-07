from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import ChatConversation, ChatMessage, ChatOwnerStatus, ChatTurn
from app.repositories.memory_repository import (
    MemoryRepository,
    normal_turn_filter,
    normal_turn_source_valid,
)
from app.schemas.consultation_state import StoredConversationContextV2
from app.schemas.conversation import ConversationEntry, StoredConversationContext
from app.schemas.input_guard import (
    GuardReceipt,
    GuardSafetyState,
    GuardSafetyStateV2,
    parse_guard_receipt,
    parse_guard_safety_state,
    remove_invalidated_safety_sources,
    safety_signals,
)
from app.schemas.input_guard_qualification import (
    GuardDispatch,
    GuardExecutionV4,
    GuardSafetyMutationBatch,
)
from app.schemas.input_guard_review import GuardSafetyMutation
from app.schemas.input_guard_support import GuardSupportReceiptV6, pending_support

_ENTRY = TypeAdapter(ConversationEntry)
_GUARD_INPUT_PLACEHOLDER = "[input omitted]"
_CONTEXT_KEYS = {
    "productStyle",
    "consultationParent",
    "cautionEvidence",
    "ownedLook",
    "compound",
    "schemaVersion",
    "currentGoal",
    "product",
    "style",
    "styleCandidates",
    "styleConditions",
    "pendingGoal",
    "memoryRevocationEpoch",
    "memoryRefs",
}
_FORBIDDEN = {
    "executionauthority",
    "executionhandle",
    "requestbudget",
    "checkactive",
    "memoryaccess",
    "principalkey",
    "authorization",
    "sessiontoken",
    "sessionid",
    "resultsetid",
    "faceimage",
    "facevideo",
    "accesstoken",
    "refreshtoken",
    "chatcontext",
    "token",
    "session",
    "apikey",
    "password",
    "secret",
    "prompt",
    "rawtoolresult",
    "image",
    "imagedata",
    "imagebase64",
    "video",
    "videoframe",
}
_DISPLAY_KEYS = {
    "consultation",
    "ownedLookOptions",
    "compound",
    "appliedMemories",
    "products",
    "styleCandidates",
    "styleRecipe",
    "optionSearch",
    "ingredientResults",
    "evidence",
    "knowledge",
    "deviceAction",
    "inputGuard",
    "ingredientComparison",
    "fragranceSearchSummary",
    "resultType",
    "styleStatus",
    "styleContext",
    "styleConditions",
    "resultContext",
}


def _check_safe(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or key.replace("_", "").lower() in _FORBIDDEN:
                raise ValueError("Sensitive or invalid field in persistent data")
            _check_safe(item)
    elif isinstance(value, list):
        for item in value:
            _check_safe(item)


def _check_display(value: dict) -> None:
    if set(value) - _DISPLAY_KEYS:
        raise ValueError("Unknown display field")
    if "inputGuard" in value:
        marker = value["inputGuard"]
        if (
            value.get("deviceAction") != "skin_report_type"
            or not isinstance(marker, dict)
            or set(marker) != {"decision", "contextEligible"}
            or marker["decision"] != "ALLOW"
            or marker["contextEligible"] is not True
        ):
            raise ValueError("Invalid device action guard marker")
    _check_safe(value)


def _check_context(value: dict) -> None:
    version = value.get("schemaVersion", 1)
    if type(version) is not int or version not in {1, 2}:
        raise ValueError("Unknown conversation context version")
    keys = _CONTEXT_KEYS | (
        {
            "referenceResults",
            "activeReferenceSnapshotId",
            "selectionRevision",
        }
        if version == 2
        else set()
    )
    if set(value) - keys:
        raise ValueError("Unknown conversation context field")
    if version == 2:
        StoredConversationContextV2.model_validate(value)
    _check_safe(value)


class ConversationRepository:
    """All writes participate in the caller's transaction and never commit independently."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ensure_active_owner(self, owner_id: str) -> bool:
        await self.session.execute(
            insert(ChatOwnerStatus).values(owner_id=owner_id).on_conflict_do_nothing()
        )
        status = await self.session.scalar(
            select(ChatOwnerStatus.status)
            .where(ChatOwnerStatus.owner_id == owner_id)
            .with_for_update()
        )
        return status == "ACTIVE"

    async def get(self, owner_id: str, conversation_id: UUID) -> ChatConversation | None:
        return await self.session.scalar(
            select(ChatConversation)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
        )

    async def list(self, owner_id: str, limit: int = 20) -> list[ChatConversation]:
        rows = await self.session.scalars(
            select(ChatConversation)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
            .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc())
            .limit(limit)
        )
        return list(rows)

    async def list_page(
        self, owner_id: str, limit: int, before: tuple[datetime, UUID] | None = None
    ) -> list[ChatConversation]:
        stmt = (
            select(ChatConversation)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
        )
        if before:
            stmt = stmt.where(
                or_(
                    ChatConversation.updated_at < before[0],
                    and_(ChatConversation.updated_at == before[0], ChatConversation.id < before[1]),
                )
            )
        rows = await self.session.scalars(
            stmt.order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc()).limit(
                limit
            )
        )
        return list(rows)

    async def first_user_messages(
        self, owner_id: str, conversation_ids: list[UUID]
    ) -> dict[UUID, str]:
        if not conversation_ids:
            return {}
        first_text = (
            select(ChatMessage.text)
            .where(ChatMessage.conversation_id == ChatConversation.id, ChatMessage.role == "user")
            .order_by(ChatMessage.sequence)
            .limit(1)
            .correlate(ChatConversation)
            .scalar_subquery()
        )
        rows = await self.session.execute(
            select(ChatConversation.id, first_text)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.id.in_(conversation_ids),
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
                ChatConversation.subject_json["type"].astext == "general",
            )
        )
        return {room_id: text for room_id, text in rows if text is not None}

    async def get_creation(self, owner_id: str, request_id: UUID) -> ChatTurn | None:
        return await self.session.get(ChatTurn, (owner_id, request_id))

    async def _creation_for_room(self, owner_id: str, conversation_id: UUID) -> ChatTurn | None:
        return await self.session.scalar(
            select(ChatTurn).where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.operation == "conversation_create",
                ChatTurn.result_resource_id == conversation_id,
            )
        )

    async def room_deletion_completed(self, owner_id: str, conversation_id: UUID) -> bool:
        creation = await self._creation_for_room(owner_id, conversation_id)
        return creation is not None and creation.result_payload == {"roomDeletionComplete": True}

    async def room_chat_request_ids(self, owner_id: str, conversation_id: UUID) -> list[UUID]:
        return list(
            await self.session.scalars(
                select(ChatTurn.request_id).where(
                    ChatTurn.owner_id == owner_id,
                    ChatTurn.conversation_id == conversation_id,
                    ChatTurn.operation == "chat",
                )
            )
        )

    async def record_creation(
        self, owner_id: str, request_id: UUID, fingerprint: str, conversation_id: UUID
    ) -> None:
        self.session.add(
            ChatTurn(
                owner_id=owner_id,
                request_id=request_id,
                operation="conversation_create",
                fingerprint=fingerprint,
                status="COMMITTED",
                result_resource_id=conversation_id,
                result_version=0,
            )
        )
        await self.session.flush()

    async def create(
        self, owner_id: str, conversation_id: UUID, thread_id: UUID, subject: dict
    ) -> ChatConversation | None:
        validated = _ENTRY.validate_python(subject).model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        if not await self.ensure_active_owner(owner_id):
            return None
        row = ChatConversation(
            id=conversation_id, owner_id=owner_id, thread_id=thread_id, subject_json=validated
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def update_context(
        self, owner_id: str, conversation_id: UUID, expected_version: int, context: dict
    ) -> int | None:
        _check_context(context)
        if not await self.ensure_active_owner(owner_id):
            return None
        result = await self.session.execute(
            update(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatConversation.conversation_version == expected_version,
            )
            .values(
                context_json=context,
                conversation_version=expected_version + 1,
                updated_at=func.now(),
            )
            .returning(ChatConversation.conversation_version)
        )
        return result.scalar_one_or_none()

    async def add_message(self, owner_id: str, conversation_id: UUID, message: ChatMessage) -> bool:
        _check_display(message.display_payload or {})
        if not await self.ensure_active_owner(owner_id) or not await self.get(
            owner_id, conversation_id
        ):
            return False
        if message.conversation_id != conversation_id:
            raise ValueError("Message conversation mismatch")
        self.session.add(message)
        await self.session.flush()
        return True

    async def messages(
        self, owner_id: str, conversation_id: UUID, limit: int = 50
    ) -> list[ChatMessage]:
        rows = await self.session.scalars(
            select(ChatMessage)
            .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatMessage.conversation_id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
            .order_by(ChatMessage.sequence)
            .limit(limit)
        )
        return list(rows)

    async def recent_messages(self, owner_id: str, conversation_id: UUID) -> list[ChatMessage]:
        rows = await self.session.scalars(
            select(ChatMessage)
            .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .join(
                ChatTurn,
                and_(
                    ChatTurn.owner_id == ChatConversation.owner_id,
                    ChatTurn.conversation_id == ChatMessage.conversation_id,
                    ChatTurn.request_id == ChatMessage.request_id,
                    ChatTurn.status == "COMMITTED",
                    ChatTurn.operation == "chat",
                    normal_turn_filter(),
                ),
            )
            .where(
                ChatMessage.conversation_id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
            .order_by(ChatMessage.sequence.desc())
            .limit(8)
        )
        messages = list(reversed(list(rows)))
        if not messages:
            return []
        turns = await self.session.scalars(
            select(ChatTurn).where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.request_id.in_({message.request_id for message in messages}),
            )
        )
        verified = set()
        for turn in turns:
            if not normal_turn_source_valid(turn):
                continue
            if turn.guard_contract_version == 4:
                pair = [m for m in messages if m.request_id == turn.request_id]
                if (
                    len(pair) != 2
                    or [m.role for m in pair] != ["user", "assistant"]
                    or pair[1].id != turn.response_message_id
                    or not normal_turn_source_valid(turn, pair[0].text)
                ):
                    continue
            verified.add(turn.request_id)
            if turn.guard_contract_version == 4:
                proof = GuardExecutionV4.model_validate(turn.result_payload)
                if proof.decision == "ALLOW_WITH_CAUTION":
                    for message in messages:
                        if message.request_id == turn.request_id and message.role == "assistant":
                            message._caution_execution = proof
        return [message for message in messages if message.request_id in verified]

    async def message_page(
        self, owner_id: str, conversation_id: UUID, limit: int, before: int | None = None
    ) -> list[ChatMessage]:
        stmt = (
            select(ChatMessage)
            .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatMessage.conversation_id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
        )
        if before is not None:
            stmt = stmt.where(ChatMessage.sequence < before)
        rows = await self.session.scalars(stmt.order_by(ChatMessage.sequence.desc()).limit(limit))
        return list(rows)

    async def last_sequence(self, conversation_id: UUID) -> int:
        return int(
            (
                await self.session.scalar(
                    select(func.max(ChatMessage.sequence)).where(
                        ChatMessage.conversation_id == conversation_id
                    )
                )
            )
            or 0
        )

    async def response_message(
        self, owner_id: str, conversation_id: UUID, message_id: UUID
    ) -> ChatMessage | None:
        return await self.session.scalar(
            select(ChatMessage)
            .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatMessage.id == message_id,
                ChatMessage.conversation_id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
        )

    async def guard_source_metadata(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
    ) -> tuple[UUID, datetime, list[dict]] | None:
        """Read source fences without loading user text or display payloads."""
        row = (
            await self.session.execute(
                select(ChatMessage.id, ChatMessage.created_at, ChatMessage.memory_refs)
                .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
                .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
                .where(
                    ChatMessage.conversation_id == conversation_id,
                    ChatMessage.request_id == request_id,
                    ChatMessage.role == "user",
                    ChatConversation.owner_id == owner_id,
                    ChatConversation.deleted_at.is_(None),
                    ChatOwnerStatus.status == "ACTIVE",
                )
            )
        ).one_or_none()
        if row is not None and not isinstance(row.memory_refs, list):
            raise ValueError("Invalid safety source memory metadata")
        return tuple(row) if row is not None else None

    async def reserve_turn(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        fingerprint: str,
        base_version: int,
        lease_until: datetime,
        operation: Literal["chat", "state_update"] = "chat",
    ) -> bool:
        if not await self.ensure_active_owner(owner_id):
            return False
        room = await self.get(owner_id, conversation_id)
        if room is None or room.conversation_version != base_version:
            return False
        stmt = (
            insert(ChatTurn)
            .values(
                owner_id=owner_id,
                request_id=request_id,
                conversation_id=conversation_id,
                operation=operation,
                fingerprint=fingerprint,
                fingerprint_schema=2,
                status="IN_PROGRESS",
                base_version=base_version,
                lease_until=lease_until,
            )
            .on_conflict_do_nothing()
            .returning(ChatTurn.request_id)
        )
        return (await self.session.scalar(stmt)) is not None

    async def get_turn(self, owner_id: str, request_id: UUID) -> ChatTurn | None:
        turn = await self.session.scalar(
            select(ChatTurn)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatTurn.owner_id)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatOwnerStatus.status == "ACTIVE",
            )
        )
        if turn and turn.conversation_id and not await self.get(owner_id, turn.conversation_id):
            return None
        return turn

    async def has_committed_state_update_after(
        self, owner_id: str, conversation_id: UUID, version: int
    ) -> bool:
        updates = select(ChatTurn.request_id).where(
            ChatTurn.owner_id == owner_id,
            ChatTurn.conversation_id == conversation_id,
            ChatTurn.operation == "state_update",
            ChatTurn.status == "COMMITTED",
            ChatTurn.committed_version > version,
        )
        return bool(await self.session.scalar(select(updates.exists())))

    async def expire_turn(self, owner_id: str, request_id: UUID) -> bool:
        result = await self.session.execute(
            update(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.lease_until <= func.clock_timestamp(),
            )
            .values(status="INTERRUPTED", updated_at=func.now(), error_code="lease_expired")
            .returning(ChatTurn.request_id)
        )
        return result.scalar_one_or_none() is not None

    async def expire_room_turns(self, owner_id: str, conversation_id: UUID) -> None:
        await self.session.execute(
            update(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.lease_until <= func.clock_timestamp(),
            )
            .values(status="INTERRUPTED", updated_at=func.now(), error_code="lease_expired")
        )

    async def cancel_turn(self, owner_id: str, conversation_id: UUID, request_id: UUID):
        # Match finish_turn's owner -> room -> turn lock order. The winner is durable.
        if not await self.ensure_active_owner(owner_id):
            return None
        room = await self.session.scalar(
            select(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if room is None:
            return None
        turn = await self.session.scalar(
            select(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.request_id == request_id,
                ChatTurn.operation == "chat",
            )
            .with_for_update()
        )
        if turn is None:
            return None
        if turn.status == "IN_PROGRESS":
            turn.status = "INTERRUPTED"
            turn.error_code = "user_cancelled"
            turn.updated_at = datetime.now(UTC)
        return {
            "requestId": str(request_id),
            "status": turn.status,
            "conversationVersion": room.conversation_version,
        }

    async def execution_active(self, owner_id, conversation_id, request_id, base_version):
        return bool(
            await self.session.scalar(
                select(ChatTurn.request_id)
                .join(ChatConversation, ChatConversation.id == ChatTurn.conversation_id)
                .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatTurn.owner_id)
                .where(
                    ChatTurn.owner_id == owner_id,
                    ChatTurn.conversation_id == conversation_id,
                    ChatTurn.request_id == request_id,
                    ChatTurn.status == "IN_PROGRESS",
                    ChatTurn.lease_until > func.clock_timestamp(),
                    ChatTurn.base_version == base_version,
                    ChatConversation.conversation_version == base_version,
                    ChatConversation.deleted_at.is_(None),
                    ChatOwnerStatus.status == "ACTIVE",
                )
            )
        )

    async def interrupt_turn(self, owner_id: str, request_id: UUID, attempt: int) -> None:
        await self.session.execute(
            update(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.attempt_count == attempt,
            )
            .values(status="INTERRUPTED", updated_at=func.now(), error_code="execution_uncertain")
        )

    async def fail_turn(
        self, owner_id: str, request_id: UUID, attempt: int, error_code: str
    ) -> None:
        await self.session.execute(
            update(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.attempt_count == attempt,
                ChatTurn.lease_until > func.clock_timestamp(),
            )
            .values(status="FAILED", updated_at=func.now(), error_code=error_code[:64])
        )

    async def active_guard_execution(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        fingerprint: str,
        base_version: int,
        attempt: int,
        *,
        exclusive: bool = False,
        failure_cleanup: bool = False,
        execution_proof: GuardExecutionV4 | None = None,
    ) -> tuple[ChatConversation, ChatOwnerStatus, ChatTurn] | None:
        """Read a reserved execution under short shared locks in the caller's transaction."""
        result = await self.session.execute(
            select(ChatConversation, ChatOwnerStatus, ChatTurn)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .join(
                ChatTurn,
                and_(
                    ChatTurn.conversation_id == ChatConversation.id,
                    ChatTurn.owner_id == ChatConversation.owner_id,
                ),
            )
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatConversation.conversation_version == base_version,
                ChatOwnerStatus.status == "ACTIVE",
                ChatTurn.request_id == request_id,
                ChatTurn.operation == "chat",
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.fingerprint == fingerprint,
                ChatTurn.base_version == base_version,
                ChatTurn.attempt_count == attempt,
                ChatTurn.lease_until > func.clock_timestamp(),
                or_(
                    and_(ChatTurn.guard_contract_version == 0, ChatTurn.result_payload.is_(None)),
                    and_(
                        ChatTurn.guard_contract_version == 4,
                        ChatTurn.result_payload["kind"].astext == "INPUT_GUARD_PENDING",
                    ),
                ),
            )
            .with_for_update(read=not exclusive)
            .execution_options(populate_existing=True)
        )
        row = result.one_or_none()
        if row is None:
            return None
        room, owner, turn = row
        if turn.guard_contract_version == 4:
            self._pending_dispatch(
                turn, room, allow_expired=failure_cleanup, execution_proof=execution_proof
            )
        return room, owner, turn

    @staticmethod
    def _pending_dispatch(turn, room, frame=None, *, allow_expired=False, execution_proof=None):
        frame = (
            GuardDispatch.model_validate(turn.result_payload)
            if frame is None
            else GuardDispatch.model_validate(frame.model_dump(mode="json"))
        )
        bound = frame.binding
        deadline_ms = frame.deadline_ms
        if execution_proof is not None:
            execution_proof = GuardExecutionV4.model_validate(
                execution_proof.model_dump(mode="json"),
            )
            if (
                execution_proof.binding != bound
                or execution_proof.dispatch != frame
                or execution_proof.decision not in {"ALLOW", "ALLOW_WITH_CAUTION"}
            ):
                raise ValueError("Normal execution lost its exact Guard dispatch")
            frame.validate_completion(execution_proof)
            deadline_ms = frame.execution_deadline_ms or frame.deadline_ms
        if (
            bound.owner_id != turn.owner_id
            or bound.scope_kind != "conversation"
            or bound.scope_id != room.id
            or bound.request_id != turn.request_id
            or bound.input_fingerprint != turn.fingerprint
            or frame.base_version != turn.base_version
            or frame.attempt != turn.attempt_count
            or frame.deadline_ms > int(turn.lease_until.timestamp() * 1000)
            or frame.execution_deadline_ms is not None
            and frame.execution_deadline_ms > int(turn.lease_until.timestamp() * 1000)
            or (execution_proof is not None or not allow_expired)
            and int(datetime.now(UTC).timestamp() * 1000) >= deadline_ms
        ):
            raise ValueError("Expired or mismatched persistent Guard dispatch")
        return frame

    async def change_guard_dispatch(
        self,
        binding,
        base_version,
        attempt,
        *,
        initial=None,
        expected_nonce=None,
        role=None,
        acknowledgement=None,
    ):
        """Short caller-owned transaction; no model I/O or lease extension under these locks."""
        rows = await self.active_guard_execution(
            binding.owner_id,
            binding.scope_id,
            binding.request_id,
            binding.input_fingerprint,
            base_version,
            attempt,
            exclusive=True,
        )
        if rows is None:
            return None
        room, _, turn = rows
        if initial is not None:
            if (
                turn.guard_contract_version != 0
                or turn.result_payload is not None
                or expected_nonce is not None
                or role is not None
                or acknowledgement is not None
            ):
                raise ValueError("Persistent Guard execution already started")
            frame = GuardDispatch.model_validate(initial.model_dump(mode="json"))
            if (
                frame.binding != binding
                or frame.base_version != base_version
                or frame.attempt != attempt
                or frame.roles
                or frame.results
                or frame.uncertain
            ):
                raise ValueError("Invalid initial persistent Guard execution")
        else:
            frame = self._pending_dispatch(turn, room)
            if frame.binding != binding or frame.nonce != expected_nonce or role is None:
                raise ValueError("Persistent Guard execution ownership changed")
            now = int(datetime.now(UTC).timestamp() * 1000)
            frame = (
                frame.claim(role, now)
                if acknowledgement is None
                else frame.acknowledge(role, now_ms=now, **acknowledgement)
            )
        self._pending_dispatch(turn, room, frame)
        turn.guard_contract_version = 4
        turn.result_payload = frame.model_dump(mode="json")
        await self.session.flush()
        return frame

    async def invalidated_guard_safety_sources(
        self,
        owner_id: str,
        conversation_id: UUID,
        state: GuardSafetyState | GuardSafetyStateV2,
    ) -> set[UUID]:
        """Verify provenance and distinguish revocation proof from corrupt/missing data."""
        versions, removed, cutoffs = await MemoryRepository(self.session).memory_fence(owner_id)
        cutoff = cutoffs.get(str(conversation_id))
        signals = safety_signals(state)
        source_ids = (
            {s.source_request_id for s in signals}
            | {getattr(s, "episode_id", s.source_request_id) for s in signals}
            | {p.source_request_id for p in pending_support(state)}
        )
        verified, invalidated = {}, set()
        for source_id in source_ids:
            source = await self.get_turn(owner_id, source_id)
            if (
                source is None
                or source.conversation_id != conversation_id
                or source.operation != "chat"
                or source.status != "COMMITTED"
            ):
                raise ValueError("Invalid safety source")
            metadata = await self.guard_source_metadata(owner_id, conversation_id, source_id)
            if metadata is None:
                raise ValueError("Missing safety source metadata")
            message_id, created_at, refs = metadata
            for ref in refs:
                if (
                    not isinstance(ref, dict)
                    or set(ref) != {"memoryId", "version"}
                    or not isinstance(ref["memoryId"], str)
                    or type(ref["version"]) is not int
                ):
                    raise ValueError("Invalid safety source memory reference")
            revoked = str(message_id) in removed or bool(cutoff and created_at <= cutoff)
            if not revoked and any(ref["memoryId"] not in versions for ref in refs):
                raise ValueError("Unverified missing safety source memory reference")
            revoked = revoked or any(
                versions.get(ref["memoryId"]) != ref["version"] for ref in refs
            )
            if revoked:
                invalidated.add(source_id)
            receipt = None
            if (
                source.guard_contract_version == 4
                and source.result_payload
                and source.result_payload.get("kind") == "INPUT_GUARD_EXECUTED"
            ):
                if not normal_turn_source_valid(source) or not isinstance(
                    state, GuardSafetyStateV2
                ):
                    raise ValueError("Invalid executed safety source")
                receipt = GuardExecutionV4.model_validate(source.result_payload)
            elif source.guard_contract_version in (1, 2, 3, 4, 6):
                stored = await self.get_guard_result(
                    owner_id,
                    conversation_id,
                    source_id,
                    input_fingerprint=source.fingerprint,
                )
                if stored is None:
                    raise ValueError("Missing safety source result")
                receipt = stored[0]
            elif source.guard_contract_version != 0 or source.result_payload is not None:
                raise ValueError("Unsupported safety source")
            verified[source_id] = (source, receipt)
        for pending in pending_support(state):
            _, receipt = verified[pending.source_request_id]
            if (
                pending.owner_id != owner_id
                or pending.scope_kind != "conversation"
                or pending.scope_id != conversation_id
                or not isinstance(receipt, GuardSupportReceiptV6)
                or receipt.pending_control(pending.recorded_at) != pending
            ):
                raise ValueError("Pending support provenance mismatch")
        if isinstance(state, GuardSafetyStateV2):
            for signal in state.signals:
                for source_id in {signal.episode_id, signal.source_request_id}:
                    source, receipt = verified[source_id]
                    if signal.origin == "PAST_CLOSED":
                        if source.guard_contract_version == 4 and isinstance(
                            receipt, GuardExecutionV4
                        ):
                            report = receipt.safety_report
                            if (
                                report is None
                                or report.kind != signal.kind
                                or report.origin != signal.origin
                                or (report.episode_id or source_id) != signal.episode_id
                            ):
                                raise ValueError("Executed past report source mismatch")
                        elif source.guard_contract_version != 0:
                            raise ValueError("Past-only source requires normal completion")
                    elif receipt is not None and receipt.contract_version == 4:
                        if isinstance(receipt, GuardExecutionV4):
                            raise ValueError("Normal execution cannot source a current risk")
                        if not any(
                            r.kind == signal.kind
                            and r.origin == signal.origin
                            and (r.episode_id or source_id) == signal.episode_id
                            and (
                                source_id != signal.source_request_id
                                or r.reported_state == signal.reported_state
                            )
                            for r in receipt.safety_reports
                        ):
                            raise ValueError("Semantic safety source report mismatch")
                    elif (
                        receipt is None
                        or receipt.contract_version not in (2, 3)
                        or receipt.safety_report_kind != signal.kind
                    ):
                        raise ValueError("Safety source kind mismatch")
        return invalidated

    async def cleanup_invalidated_guard_state(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        fingerprint: str,
        base_version: int,
        attempt: int,
    ) -> bool:
        """Privacy maintenance before dispatch, not a turn completion or clinical release.

        Caller commits this short transaction separately. Never advance domain versions,
        Checkpoint pointers, history or the reserved execution's completion status.
        """
        rows = await self.active_guard_execution(
            owner_id,
            conversation_id,
            request_id,
            fingerprint,
            base_version,
            attempt,
            exclusive=True,
        )
        if rows is None:
            return False
        room, _, _ = rows
        state = parse_guard_safety_state(room.guard_state_json)
        invalidated = await self.invalidated_guard_safety_sources(owner_id, conversation_id, state)
        if not invalidated:
            return True
        cleaned = remove_invalidated_safety_sources(state, invalidated)
        if (
            await self.active_guard_execution(
                owner_id,
                conversation_id,
                request_id,
                fingerprint,
                base_version,
                attempt,
                exclusive=True,
            )
            is None
        ):
            return False
        room.guard_state_json = cleaned.model_dump(mode="json")
        await self.session.flush()
        return True

    async def renew_turn(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        attempt: int,
        lease_until: datetime,
    ) -> bool:
        active = (
            select(ChatConversation.id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
            .exists()
        )
        result = await self.session.execute(
            update(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.attempt_count == attempt,
                ChatTurn.lease_until > func.clock_timestamp(),
                active,
            )
            .values(lease_until=lease_until, updated_at=func.now())
            .returning(ChatTurn.request_id)
        )
        return result.scalar_one_or_none() is not None

    async def finish_turn(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        turn_id: UUID,
        attempt: int,
        base_version: int,
        context: dict,
        messages: list[ChatMessage],
        checkpoint_id: str | None = None,
        memory_epoch: int | None = None,
        memory_refs: list[dict] | None = None,
        memory_generation: str | None = None,
        memory_enabled: bool = False,
        *,
        guard_receipt: GuardReceipt | None = None,
        expected_context_fingerprint: str | None = None,
        safety_mutation: GuardSafetyMutation | None = None,
        safety_batch: GuardSafetyMutationBatch | None = None,
        execution_proof: GuardExecutionV4 | None = None,
    ) -> bool:
        if execution_proof is not None:
            execution_proof = GuardExecutionV4.model_validate(
                execution_proof.model_dump(mode="json"),
            )
            bound = execution_proof.binding
            text_fingerprint = (
                sha256(messages[0].text.encode()).hexdigest() if len(messages) == 2 else None
            )
            if (
                guard_receipt is not None
                or safety_batch is not None
                or bound.owner_id != owner_id
                or bound.scope_kind != "conversation"
                or bound.scope_id != conversation_id
                or bound.request_id != request_id
                or bound.context_fingerprint != expected_context_fingerprint
                or memory_epoch is None
                or memory_generation is None
                or len(messages) != 2
                or execution_proof.input_text_fingerprint != text_fingerprint
                or execution_proof.safety_report
                != (safety_mutation.report if safety_mutation else None)
            ):
                raise ValueError("Executed completion source or safety binding mismatch")
        if safety_mutation is not None and safety_batch is not None:
            raise ValueError("Ambiguous safety completion")
        if safety_batch is not None:
            safety_batch = GuardSafetyMutationBatch.model_validate(
                safety_batch.model_dump(
                    mode="json",
                )
            )
            binding = safety_batch.binding
            if (
                guard_receipt is None
                or binding.scope_kind != "conversation"
                or binding.scope_id != conversation_id
                or binding.request_id != request_id
                or binding.context_fingerprint != expected_context_fingerprint
                or memory_epoch is None
                or memory_generation is None
            ):
                raise ValueError("Persistent semantic batch binding mismatch")
            safety_batch.validate_receipt(guard_receipt, owner_id)
        if safety_mutation is not None:
            safety_mutation = GuardSafetyMutation.model_validate(
                safety_mutation.model_dump(mode="json"),
            )
            binding = safety_mutation.binding
            if (
                binding.owner_id != owner_id
                or binding.scope_kind != "conversation"
                or binding.scope_id != conversation_id
                or binding.request_id != request_id
                or binding.context_fingerprint != expected_context_fingerprint
                or memory_epoch is None
                or memory_generation is None
            ):
                raise ValueError("Safety mutation binding mismatch")
            if guard_receipt is None:
                if safety_mutation.basis != "PAST_CAUTION":
                    raise ValueError("Current risk requires a qualified terminal receipt")
            elif (
                guard_receipt.contract_version not in (2, 3)
                or guard_receipt.decision != "SAFETY_GUIDE"
                or guard_receipt.safety_report_kind != safety_mutation.report.kind
                or guard_receipt.policy_version != binding.policy_version
                or guard_receipt.question_version != binding.question_version
                or guard_receipt.basis
                != {
                    "MEDICAL_SUPPORT": "QUALIFIED_MEDICAL_SUPPORT",
                    "CRISIS_SUPPORT": "QUALIFIED_CRISIS_SUPPORT",
                }.get(safety_mutation.basis)
            ):
                raise ValueError("Safety mutation does not match the completed guard result")
        if guard_receipt is not None:
            guard_receipt = parse_guard_receipt(guard_receipt.model_dump(mode="json"))
            if getattr(guard_receipt, "safety_state_write_failed", False) and not isinstance(
                guard_receipt, GuardSupportReceiptV6
            ):
                raise ValueError("Cannot complete a failed safety state qualification")
            if isinstance(guard_receipt, GuardSupportReceiptV6) and (
                safety_mutation is not None
                or safety_batch is not None
                or guard_receipt.dispatch.binding.owner_id != owner_id
            ):
                raise ValueError("Pending support cannot qualify clinical writes or another owner")
            if guard_receipt.contract_version == 4 and (
                guard_receipt.qualification.binding.owner_id != owner_id
                or bool(guard_receipt.safety_reports) != (safety_batch is not None)
            ):
                raise ValueError("Semantic receipt lacks its complete owner-bound batch")
            if (
                guard_receipt.scope_kind != "conversation"
                or guard_receipt.scope_id != conversation_id
                or guard_receipt.request_id != request_id
                or guard_receipt.context_fingerprint != expected_context_fingerprint
                or memory_epoch is None
                or memory_generation is None
                or checkpoint_id is not None
                or memory_refs
            ):
                raise ValueError("Guard completion binding mismatch")
            if (
                len(messages) != 2
                or messages[0].text != _GUARD_INPUT_PLACEHOLDER
                or messages[0].display_payload != {}
                or messages[1].display_payload != {"products": []}
                or not messages[1].text.strip()
            ):
                raise ValueError("Invalid guard terminal messages")
        _check_context(context)
        if len(messages) != 2 or [item.role for item in messages] != ["user", "assistant"]:
            raise ValueError("A completed turn requires a user and an assistant message")
        for message in messages:
            _check_display(message.display_payload or {})
            if message.conversation_id != conversation_id:
                raise ValueError("Message conversation mismatch")
            if message.request_id not in (None, request_id):
                raise ValueError("Message request mismatch")
        if not await self.ensure_active_owner(owner_id):
            return False
        if memory_epoch is not None:
            current_epoch = await self.session.scalar(
                select(ChatOwnerStatus.revocation_epoch).where(ChatOwnerStatus.owner_id == owner_id)
            )
            if current_epoch != memory_epoch:
                return False
        if memory_generation is not None and (
            await MemoryRepository(self.session).generation(owner_id, memory_enabled)
            != memory_generation
        ):
            return False
        room = await self.session.scalar(
            select(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatConversation.conversation_version == base_version,
            )
            .with_for_update()
        )
        if room is None:
            return False
        turn = await self.session.scalar(
            select(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.operation == "chat",
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.base_version == base_version,
                ChatTurn.attempt_count == attempt,
                ChatTurn.lease_until > func.clock_timestamp(),
            )
            .with_for_update()
        )
        if turn is None:
            return False
        if (
            execution_proof is not None
            and turn.fingerprint != execution_proof.binding.input_fingerprint
        ):
            raise ValueError("Executed completion input fingerprint mismatch")
        proof = execution_proof if execution_proof is not None else guard_receipt
        if turn.guard_contract_version == 4:
            deadline_failure = (
                getattr(proof, "contract_version", None) == 5
                and proof.failure_stage == "DEADLINE"
                or isinstance(proof, GuardSupportReceiptV6)
                and proof.timed_out_at_ms is not None
            )
            pending = self._pending_dispatch(
                turn, room, allow_expired=deadline_failure, execution_proof=execution_proof
            )
            if isinstance(proof, GuardSupportReceiptV6) and proof.bounded_observations:
                if pending == proof.dispatch_before:
                    pending = pending.complete_observations(proof.bounded_observations)
                elif pending != proof.dispatch:
                    raise ValueError("Support observation lost its persistent dispatch source")
            if deadline_failure and proof.timed_out_at_ms > int(
                datetime.now(UTC).timestamp() * 1000
            ):
                raise ValueError("Future deadline snapshot is invalid")
            if proof is None or getattr(proof, "dispatch", None) != pending:
                raise ValueError("Persistent completion lost its dispatch source")
            pending.validate_completion(proof)
        elif (
            turn.guard_contract_version != 0
            or turn.result_payload is not None
            or getattr(proof, "dispatch", None) is not None
        ):
            raise ValueError("Unsupported pending chat result")
        next_safety = None
        if execution_proof is not None and pending_support(
            parse_guard_safety_state(room.guard_state_json),
        ):
            raise ValueError("Pending support forbids normal execution")
        if isinstance(guard_receipt, GuardSupportReceiptV6):
            next_safety = guard_receipt.apply(
                parse_guard_safety_state(room.guard_state_json),
                datetime.now(UTC),
            ).model_dump(mode="json")
        if safety_batch is not None:
            if turn.fingerprint != safety_batch.binding.input_fingerprint:
                raise ValueError("Semantic batch input fingerprint mismatch")
            next_safety = safety_batch.apply(
                parse_guard_safety_state(room.guard_state_json),
                datetime.now(UTC),
            ).model_dump(mode="json")
        if safety_mutation is not None:
            if turn.fingerprint != safety_mutation.binding.input_fingerprint:
                raise ValueError("Safety mutation input fingerprint mismatch")
            next_safety = safety_mutation.apply(
                parse_guard_safety_state(room.guard_state_json),
                datetime.now(UTC),
            ).model_dump(mode="json")
        if guard_receipt is not None:
            if turn.fingerprint != guard_receipt.input_fingerprint:
                raise ValueError("Guard input fingerprint mismatch")
            schema = (
                StoredConversationContextV2
                if room.context_json.get("schemaVersion") == 2
                else StoredConversationContext
            )
            stored = schema.model_validate(room.context_json)
            versions, _, _ = await MemoryRepository(self.session).memory_fence(owner_id)
            if not memory_enabled:
                versions = {}
            if stored.memory_revocation_epoch != memory_epoch or any(
                versions.get(str(ref.memory_id)) != ref.version for ref in stored.memory_refs
            ):
                context = {
                    "schemaVersion": stored.schema_version,
                    "memoryRevocationEpoch": memory_epoch,
                }
            else:
                context = dict(room.context_json)
            _check_context(context)
            turn.guard_contract_version = guard_receipt.contract_version
            turn.result_payload = guard_receipt.model_dump(mode="json")
        if execution_proof is not None:
            turn.guard_contract_version = 4
            turn.result_payload = execution_proof.model_dump(mode="json")
        if next_safety is not None:
            room.guard_state_json = next_safety
        room.context_json = context
        room.conversation_version += 1
        room.accepted_checkpoint_id = checkpoint_id
        room.accepted_checkpoint_version = room.conversation_version if checkpoint_id else None
        room.updated_at = func.now()
        turn.status = "COMMITTED"
        turn.committed_version = room.conversation_version
        turn.turn_id = turn_id
        turn.response_message_id = messages[1].id
        turn.updated_at = func.now()
        for message in messages:
            message.request_id = request_id
            message.memory_refs = memory_refs or []
        self.session.add_all(messages)
        await self.session.flush()
        return True

    async def finish_guard_reply(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        turn_id: UUID,
        attempt: int,
        base_version: int,
        receipt: GuardReceipt,
        answer: str,
        *,
        expected_context_fingerprint: str,
        memory_epoch: int,
        memory_generation: str,
        memory_enabled: bool = False,
        safety_mutation: GuardSafetyMutation | None = None,
        safety_batch: GuardSafetyMutationBatch | None = None,
    ) -> bool:
        """Persist a trusted terminal answer; callers qualify policy evidence, never raw input."""
        sequence = await self.last_sequence(conversation_id)
        return await self.finish_turn(
            owner_id,
            conversation_id,
            request_id,
            turn_id,
            attempt,
            base_version,
            {},
            [
                ChatMessage(
                    id=uuid4(),
                    conversation_id=conversation_id,
                    sequence=sequence + 1,
                    role="user",
                    text=_GUARD_INPUT_PLACEHOLDER,
                    display_payload={},
                ),
                ChatMessage(
                    id=uuid4(),
                    conversation_id=conversation_id,
                    sequence=sequence + 2,
                    role="assistant",
                    text=answer,
                    display_payload={"products": []},
                ),
            ],
            memory_epoch=memory_epoch,
            memory_generation=memory_generation,
            memory_enabled=memory_enabled,
            guard_receipt=receipt,
            expected_context_fingerprint=expected_context_fingerprint,
            safety_mutation=safety_mutation,
            safety_batch=safety_batch,
        )

    async def get_guard_result(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        *,
        input_fingerprint: str,
    ) -> tuple[GuardReceipt, ChatTurn, ChatMessage] | None:
        """Read a validated terminal replay without rerunning classification or writing state."""
        turn = await self.get_turn(owner_id, request_id)
        if turn is None or turn.conversation_id != conversation_id or turn.operation != "chat":
            return None
        if turn.guard_contract_version == 0 and turn.result_payload is None:
            return None
        if (
            turn.guard_contract_version == 4
            and turn.result_payload
            and turn.result_payload.get("kind") == "INPUT_GUARD_EXECUTED"
        ):
            if not normal_turn_source_valid(turn):
                raise ValueError("Invalid stored normal execution proof")
            return None
        if turn.guard_contract_version not in (1, 2, 3, 4, 5, 6):
            raise ValueError("Unsupported stored guard contract")
        receipt = parse_guard_receipt(turn.result_payload)
        if receipt.contract_version == 4 and receipt.qualification.binding.owner_id != owner_id:
            raise ValueError("Stored semantic receipt owner mismatch")
        if receipt.contract_version in (5, 6) and receipt.dispatch.binding.owner_id != owner_id:
            raise ValueError("Stored failure receipt owner mismatch")
        if receipt.contract_version != turn.guard_contract_version:
            raise ValueError("Stored guard version mismatch")
        if (
            receipt.scope_kind != "conversation"
            or receipt.scope_id != conversation_id
            or receipt.request_id != request_id
            or receipt.input_fingerprint != turn.fingerprint
            or turn.status != "COMMITTED"
            or turn.base_version is None
            or turn.committed_version != turn.base_version + 1
            or turn.turn_id is None
            or turn.response_message_id is None
        ):
            raise ValueError("Invalid stored guard result binding")
        if input_fingerprint != receipt.input_fingerprint:
            return None
        message = await self.response_message(owner_id, conversation_id, turn.response_message_id)
        if (
            message is None
            or message.role != "assistant"
            or message.request_id != request_id
            or message.memory_refs
            or message.display_payload != {"products": []}
            or not message.text.strip()
        ):
            raise ValueError("Invalid stored guard response")
        return receipt, turn, message

    async def get_execution_result(self, owner_id, conversation_id, request_id):
        turn = await self.get_turn(owner_id, request_id)
        if (
            turn is None
            or turn.conversation_id != conversation_id
            or turn.guard_contract_version != 4
            or not normal_turn_source_valid(turn)
        ):
            raise ValueError("Invalid stored executed result")
        reply = await self.response_message(owner_id, conversation_id, turn.response_message_id)
        if reply is None or reply.role != "assistant" or reply.request_id != request_id:
            raise ValueError("Executed result response pointer mismatch")
        questions = list(
            await self.session.scalars(
                select(ChatMessage.text)
                .where(
                    ChatMessage.conversation_id == conversation_id,
                    ChatMessage.request_id == request_id,
                    ChatMessage.role == "user",
                )
                .limit(2)
            )
        )
        if len(questions) != 1 or not normal_turn_source_valid(turn, questions[0]):
            raise ValueError("Executed result question text mismatch")
        return GuardExecutionV4.model_validate(turn.result_payload)

    async def finish_state_update(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        attempt: int,
        base_version: int,
        context: dict,
        memory_epoch: int | None = None,
        memory_generation: str | None = None,
        memory_enabled: bool = False,
    ) -> dict | None:
        _check_context(context)
        if not await self.ensure_active_owner(owner_id):
            return None
        if memory_epoch is not None:
            current_epoch = await self.session.scalar(
                select(ChatOwnerStatus.revocation_epoch).where(ChatOwnerStatus.owner_id == owner_id)
            )
            if current_epoch != memory_epoch:
                return None
        if memory_generation is not None and (
            await MemoryRepository(self.session).generation(owner_id, memory_enabled)
            != memory_generation
        ):
            return None
        room = await self.session.scalar(
            select(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatConversation.conversation_version == base_version,
            )
            .with_for_update()
        )
        if room is None:
            return None
        turn = await self.session.scalar(
            select(ChatTurn)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.request_id == request_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.operation == "state_update",
                ChatTurn.status == "IN_PROGRESS",
                ChatTurn.base_version == base_version,
                ChatTurn.attempt_count == attempt,
                ChatTurn.lease_until > func.clock_timestamp(),
            )
            .with_for_update()
        )
        if turn is None:
            return None
        snapshot = {
            "conversationId": str(conversation_id),
            "conversationVersion": base_version + 1,
            "context": context,
        }
        _check_safe(snapshot)
        room.context_json = context
        room.conversation_version = base_version + 1
        room.updated_at = func.now()
        turn.status = "COMMITTED"
        turn.committed_version = base_version + 1
        turn.result_version = base_version + 1
        turn.result_resource_id = conversation_id
        turn.result_payload = snapshot
        turn.updated_at = func.now()
        await self.session.flush()
        return snapshot

    async def finish_reply(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        turn_id: UUID,
        attempt: int,
        base_version: int,
        context: dict,
        question: str,
        answer: str,
        display: dict,
        checkpoint_id: str | None = None,
        memory_epoch: int | None = None,
        memory_refs: list[dict] | None = None,
        memory_generation: str | None = None,
        memory_enabled: bool = False,
        *,
        safety_mutation: GuardSafetyMutation | None = None,
        expected_context_fingerprint: str | None = None,
        execution_proof: GuardExecutionV4 | None = None,
    ) -> bool:
        sequence = await self.last_sequence(conversation_id)
        self._pending_reply_text = None
        written = await self.finish_turn(
            owner_id,
            conversation_id,
            request_id,
            turn_id,
            attempt,
            base_version,
            context,
            [
                ChatMessage(
                    id=uuid4(),
                    conversation_id=conversation_id,
                    sequence=sequence + 1,
                    role="user",
                    text=question,
                    display_payload={},
                ),
                ChatMessage(
                    id=uuid4(),
                    conversation_id=conversation_id,
                    sequence=sequence + 2,
                    role="assistant",
                    text=answer,
                    display_payload=display,
                ),
            ],
            checkpoint_id,
            memory_epoch,
            memory_refs,
            memory_generation,
            memory_enabled,
            safety_mutation=safety_mutation,
            expected_context_fingerprint=expected_context_fingerprint,
            execution_proof=execution_proof,
        )
        if written:
            self._pending_reply_text = (
                owner_id,
                conversation_id,
                request_id,
                turn_id,
                base_version + 1,
            )
        return written

    async def finalize_reply_text(
        self,
        owner_id: str,
        conversation_id: UUID,
        request_id: UUID,
        turn_id: UUID,
        committed_version: int,
        answer: str,
    ) -> bool:
        """Finalize only this transaction's new reply after its memory proposal is checked."""
        if getattr(self, "_pending_reply_text", None) != (
            owner_id,
            conversation_id,
            request_id,
            turn_id,
            committed_version,
        ):
            return False
        target = (
            select(ChatTurn.response_message_id)
            .join(ChatConversation, ChatConversation.id == ChatTurn.conversation_id)
            .where(
                ChatTurn.owner_id == owner_id,
                ChatTurn.conversation_id == conversation_id,
                ChatTurn.request_id == request_id,
                ChatTurn.turn_id == turn_id,
                ChatTurn.operation == "chat",
                ChatTurn.status == "COMMITTED",
                ChatTurn.committed_version == committed_version,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
                ChatConversation.conversation_version == committed_version,
            )
        )
        result = await self.session.execute(
            update(ChatMessage)
            .where(
                ChatMessage.id.in_(target),
                ChatMessage.conversation_id == conversation_id,
                ChatMessage.request_id == request_id,
                ChatMessage.role == "assistant",
            )
            .values(text=answer)
            .returning(ChatMessage.id)
        )
        written = result.scalar_one_or_none() is not None
        self._pending_reply_text = None
        return written

    async def mark_deleted(self, owner_id: str, conversation_id: UUID) -> bool:
        if not await self.ensure_active_owner(owner_id):
            return False
        result = await self.session.execute(
            update(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
            )
            .values(deleted_at=func.now(), updated_at=func.now())
            .returning(ChatConversation.id)
        )
        return result.scalar_one_or_none() is not None

    async def deleting_thread(self, owner_id: str, conversation_id: UUID) -> UUID | None:
        return await self.session.scalar(
            select(ChatConversation.thread_id)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatOwnerStatus.status == "ACTIVE",
                ChatConversation.deleted_at.is_not(None),
            )
        )

    async def purge_deleted(self, owner_id: str, conversation_id: UUID) -> bool:
        if not await self.ensure_active_owner(owner_id):
            return False
        result = await self.session.execute(
            delete(ChatConversation)
            .where(
                ChatConversation.id == conversation_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_not(None),
            )
            .returning(ChatConversation.id)
        )
        if result.scalar_one_or_none() is None:
            return False
        creation = await self._creation_for_room(owner_id, conversation_id)
        if creation is not None:
            creation.result_payload = {"roomDeletionComplete": True}
        return True
