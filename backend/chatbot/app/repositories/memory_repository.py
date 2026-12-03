from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import (
    ChatConversation,
    ChatMemory,
    ChatMemoryProposal,
    ChatMemoryProposalGroup,
    ChatMemoryProposalItem,
    ChatMemorySource,
    ChatMessage,
    ChatOwnerStatus,
    ChatTurn,
)
from app.schemas.input_guard_qualification import GuardExecutionV4


def normal_turn_filter():
    """SQL prefilter; readers also validate the complete v4 proof before consuming content."""
    payload = ChatTurn.result_payload
    return or_(
        and_(ChatTurn.guard_contract_version == 0, payload.is_(None)),
        and_(
            ChatTurn.guard_contract_version == 4,
            payload["contractVersion"].astext == "4",
            payload["kind"].astext == "INPUT_GUARD_EXECUTED",
            payload["decision"].astext.in_(("ALLOW", "ALLOW_WITH_CAUTION")),
            payload["normalExecutionAllowed"].astext == "true",
            payload["contextEligible"].astext == "true",
            payload["memorySourceEligible"].astext == "true",
        ),
    )


def normal_turn_source_valid(turn, question=None):
    if turn.operation != "chat" or turn.status != "COMMITTED":
        return False
    if turn.guard_contract_version == 0:
        return turn.result_payload is None
    if turn.guard_contract_version != 4:
        return False
    payload = turn.result_payload
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != "INPUT_GUARD_EXECUTED"
        or type(payload.get("contractVersion")) is not int
        or payload["contractVersion"] != 4
    ):
        return False
    try:
        proof = GuardExecutionV4.model_validate(turn.result_payload)
    except (ValueError, TypeError):
        return False
    bound = proof.binding
    return (
        bound.owner_id == turn.owner_id
        and bound.scope_kind == "conversation"
        and bound.scope_id == turn.conversation_id
        and bound.request_id == turn.request_id
        and bound.input_fingerprint == turn.fingerprint
        and turn.base_version is not None
        and turn.committed_version == turn.base_version + 1
        and turn.turn_id is not None
        and turn.response_message_id is not None
        and (
            question is None
            or sha256(question.encode()).hexdigest() == proof.input_text_fingerprint
        )
    )


async def verified_memory_source(session, owner_id, message_id):
    row = (
        await session.execute(
            select(ChatTurn, ChatMessage.text)
            .join(
                ChatMessage,
                and_(
                    ChatMessage.request_id == ChatTurn.request_id,
                    ChatMessage.conversation_id == ChatTurn.conversation_id,
                ),
            )
            .where(
                ChatMessage.id == message_id,
                ChatTurn.owner_id == owner_id,
                memory_source_eligible(owner_id),
            ),
        )
    ).one_or_none()
    if row is None:
        return False
    turn, question = row
    if not normal_turn_source_valid(turn, question):
        return False
    if turn.guard_contract_version == 0:
        return True
    reply = await session.scalar(
        select(ChatMessage.id).where(
            ChatMessage.id == turn.response_message_id,
            ChatMessage.conversation_id == turn.conversation_id,
            ChatMessage.request_id == turn.request_id,
            ChatMessage.role == "assistant",
        )
    )
    return reply is not None


def memory_source_eligible(owner_id: str):
    """Only recognized, completed user turns may supply personal memory content."""
    return (
        select(ChatTurn.request_id)
        .join(ChatConversation, ChatConversation.id == ChatTurn.conversation_id)
        .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatConversation.owner_id)
        .where(
            ChatMessage.role == "user",
            ChatTurn.request_id == ChatMessage.request_id,
            ChatTurn.conversation_id == ChatMessage.conversation_id,
            ChatTurn.owner_id == owner_id,
            ChatConversation.owner_id == owner_id,
            ChatConversation.deleted_at.is_(None),
            ChatOwnerStatus.status == "ACTIVE",
            ChatTurn.operation == "chat",
            ChatTurn.status == "COMMITTED",
            normal_turn_filter(),
            # Caution remains normal history/clinical evidence, never personal memory content.
            or_(
                ChatTurn.guard_contract_version == 0,
                ChatTurn.result_payload["decision"].astext == "ALLOW",
            ),
        )
        .correlate(ChatMessage)
        .exists()
    )


class MemoryRepository:
    """Caller owns consent validation and transaction commit."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _lock_active(self, owner_id: str) -> bool:
        status = await self.session.scalar(
            select(ChatOwnerStatus.status)
            .where(ChatOwnerStatus.owner_id == owner_id)
            .with_for_update()
        )
        return status == "ACTIVE"

    async def get(
        self, owner_id: str, memory_id: UUID, schema_version: int = 1
    ) -> ChatMemory | None:
        return await self.session.scalar(
            select(ChatMemory)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatMemory.owner_id)
            .where(
                ChatMemory.id == memory_id,
                ChatMemory.owner_id == owner_id,
                ChatMemory.schema_version == schema_version,
                ChatMemory.revoked_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
        )

    async def list(self, owner_id: str, schema_version: int = 1) -> list[ChatMemory]:
        rows = await self.session.scalars(
            select(ChatMemory)
            .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatMemory.owner_id)
            .where(
                ChatMemory.owner_id == owner_id,
                ChatMemory.schema_version == schema_version,
                ChatMemory.revoked_at.is_(None),
                ChatOwnerStatus.status == "ACTIVE",
            )
            .order_by(ChatMemory.created_at, ChatMemory.id)
        )
        return list(rows)

    async def consultation_rows(self, owner_id: str) -> list[ChatMemory]:
        return list(
            await self.session.scalars(
                select(ChatMemory)
                .join(ChatOwnerStatus, ChatOwnerStatus.owner_id == ChatMemory.owner_id)
                .where(
                    ChatMemory.owner_id == owner_id,
                    ChatMemory.revoked_at.is_(None),
                    ChatMemory.consent_scope == "future_consultations",
                    ChatOwnerStatus.status == "ACTIVE",
                    ChatOwnerStatus.memory_enabled.is_(True),
                )
            )
        )

    async def owner_epoch(self, owner_id: str) -> int | None:
        return await self.session.scalar(
            select(ChatOwnerStatus.revocation_epoch).where(
                ChatOwnerStatus.owner_id == owner_id, ChatOwnerStatus.status == "ACTIVE"
            )
        )

    async def owner_settings(self, owner_id: str) -> ChatOwnerStatus | None:
        return await self.session.scalar(
            select(ChatOwnerStatus).where(
                ChatOwnerStatus.owner_id == owner_id, ChatOwnerStatus.status == "ACTIVE"
            )
        )

    async def personalization_enabled(self, owner_id: str) -> bool:
        return bool(
            await self.session.scalar(
                select(ChatOwnerStatus.memory_enabled).where(
                    ChatOwnerStatus.owner_id == owner_id, ChatOwnerStatus.status == "ACTIVE"
                )
            )
        )

    async def clear_pending(self, owner_id: str) -> None:
        await self.session.execute(
            delete(ChatMemoryProposal).where(
                ChatMemoryProposal.owner_id == owner_id,
                ChatMemoryProposal.consumed_at.is_(None),
            )
        )
        groups = select(ChatMemoryProposalGroup.id).where(
            ChatMemoryProposalGroup.owner_id == owner_id
        )
        await self.session.execute(
            delete(ChatMemoryProposalItem).where(
                ChatMemoryProposalItem.group_id.in_(groups),
                ChatMemoryProposalItem.status.in_(("pending", "deferred")),
            )
        )

    async def clear_approved(self, owner_id: str) -> None:
        await self.session.execute(
            update(ChatMemory)
            .where(ChatMemory.owner_id == owner_id, ChatMemory.revoked_at.is_(None))
            .values(
                value_json=None,
                display_value=None,
                applicability_json=None,
                revoked_at=func.now(),
                updated_at=func.now(),
            )
        )

    async def generation(self, owner_id: str, enabled: bool) -> str:
        if not enabled:
            return sha256(b"disabled").hexdigest()
        rows = await self.session.execute(
            select(ChatMemory.id, ChatMemory.version)
            .where(ChatMemory.owner_id == owner_id, ChatMemory.revoked_at.is_(None))
            .order_by(ChatMemory.id)
        )
        value = "enabled:" + ",".join(f"{row.id}:{row.version}" for row in rows)
        return sha256(value.encode()).hexdigest()

    async def memory_fence(
        self, owner_id: str
    ) -> tuple[dict[str, int], set[str], dict[str, datetime]]:
        legacy = (
            select(
                ChatMemory.id,
                ChatMemory.version,
                ChatMemory.revoked_at,
                ChatMemory.updated_at,
                ChatMemory.source_message_id,
                ChatMessage.conversation_id,
            )
            .outerjoin(ChatMessage, ChatMessage.id == ChatMemory.source_message_id)
            .where(ChatMemory.owner_id == owner_id, ChatMemory.schema_version == 1)
        )
        structured = (
            select(
                ChatMemory.id,
                ChatMemory.version,
                ChatMemory.revoked_at,
                ChatMemory.updated_at,
                ChatMemorySource.message_id,
                ChatMessage.conversation_id,
            )
            .outerjoin(ChatMemorySource, ChatMemorySource.memory_id == ChatMemory.id)
            .outerjoin(ChatMessage, ChatMessage.id == ChatMemorySource.message_id)
            .where(ChatMemory.owner_id == owner_id, ChatMemory.schema_version == 2)
        )
        rows = await self.session.execute(legacy.union_all(structured))
        values = list(rows)
        cutoffs = {}
        for row in values:
            if row.conversation_id and (row.revoked_at is not None or row.version > 1):
                key = str(row.conversation_id)
                cutoff = row.revoked_at or row.updated_at
                if key not in cutoffs or cutoff > cutoffs[key]:
                    cutoffs[key] = cutoff
        return (
            {str(row.id): row.version for row in values if row.revoked_at is None},
            {
                str(row.source_message_id)
                for row in values
                if row.source_message_id and (row.revoked_at is not None or row.version > 1)
            },
            cutoffs,
        )

    async def proposal(self, owner_id: str, proposal_id: UUID) -> ChatMemoryProposal | None:
        return await self.session.scalar(
            select(ChatMemoryProposal)
            .join(ChatConversation, ChatConversation.id == ChatMemoryProposal.conversation_id)
            .where(
                ChatMemoryProposal.id == proposal_id,
                ChatMemoryProposal.owner_id == owner_id,
                ChatConversation.owner_id == owner_id,
                ChatConversation.deleted_at.is_(None),
            )
            .with_for_update(of=ChatMemoryProposal)
        )

    async def create(
        self,
        owner_id: str,
        memory_id: UUID,
        kind: str,
        key: str,
        value: dict,
        consent_scope: str,
        confirmed_at: datetime,
        source_message_id: UUID | None = None,
    ) -> ChatMemory | None:
        if not await self._lock_active(owner_id):
            return None
        if source_message_id is not None:
            source = await self.session.scalar(
                select(ChatMessage)
                .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
                .where(
                    ChatMessage.id == source_message_id,
                    ChatConversation.owner_id == owner_id,
                    ChatConversation.deleted_at.is_(None),
                )
            )
            if source is None:
                return None
            # Pre-ledger messages have no request ID. Every ledger-bound source needs proof.
            if source.request_id is not None and not await verified_memory_source(
                self.session, owner_id, source_message_id
            ):
                return None
        row = ChatMemory(
            id=memory_id,
            owner_id=owner_id,
            kind=kind,
            memory_key=key,
            value_json=value,
            consent_scope=consent_scope,
            confirmed_at=confirmed_at,
            source_message_id=source_message_id,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def update(
        self, owner_id: str, memory_id: UUID, expected_version: int, value: dict
    ) -> int | None:
        if not await self._lock_active(owner_id):
            return None
        result = await self.session.execute(
            update(ChatMemory)
            .where(
                ChatMemory.id == memory_id,
                ChatMemory.owner_id == owner_id,
                ChatMemory.schema_version == 1,
                ChatMemory.revoked_at.is_(None),
                ChatMemory.version == expected_version,
            )
            .values(value_json=value, version=expected_version + 1, updated_at=func.now())
            .returning(ChatMemory.version)
        )
        return result.scalar_one_or_none()

    async def revoke(self, owner_id: str, memory_id: UUID, schema_version: int = 1) -> bool:
        if not await self._lock_active(owner_id):
            return False
        result = await self.session.execute(
            update(ChatMemory)
            .where(
                ChatMemory.id == memory_id,
                ChatMemory.owner_id == owner_id,
                ChatMemory.schema_version == schema_version,
                ChatMemory.revoked_at.is_(None),
            )
            .values(
                value_json=None,
                display_value=None,
                applicability_json=None,
                revoked_at=func.now(),
                updated_at=func.now(),
            )
            .returning(ChatMemory.id)
        )
        if result.scalar_one_or_none() is None:
            return (
                await self.session.scalar(
                    select(ChatMemory.id).where(
                        ChatMemory.id == memory_id,
                        ChatMemory.owner_id == owner_id,
                        ChatMemory.schema_version == schema_version,
                    )
                )
            ) is not None
        await self.session.execute(
            update(ChatOwnerStatus)
            .where(ChatOwnerStatus.owner_id == owner_id)
            .values(revocation_epoch=ChatOwnerStatus.revocation_epoch + 1, updated_at=func.now())
        )
        return True
