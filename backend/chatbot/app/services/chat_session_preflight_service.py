"""Read existing session controls before model execution; never commit domain state."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from app.core.config import get_settings
from app.core.errors import ApiError
from app.repositories.chat_session_repository import ChatSessionRepository
from app.repositories.owner_deletion_repository import legacy_owner_access
from app.schemas.chat import ChatRequest, ChatSessionRef, ChatSessionState


@dataclass(frozen=True)
class ChatSessionPreflight:
    owner_id: str | None
    conversation_id: UUID | None
    request_id: UUID
    request_fingerprint: str
    ref: ChatSessionRef | None = field(repr=False)
    state: ChatSessionState | None = field(repr=False)
    load_error: ApiError | None = field(repr=False)
    replay: bool = False

    @property
    def snapshot_fingerprint(self) -> str:
        payload = {
            "state": self.state.model_dump(mode="json") if self.state else None,
            "loadError": self.load_error.code if self.load_error else None,
        }
        return sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def guard_facts(self) -> dict:
        """Observed source facts, not Catalog/AR authorization or clinical qualification.

        No capabilities, owner identifiers, cached answer prose, or client candidate hints.
        An expired recoverable reference is distinct from an unavailable Redis lookup.
        """
        if self.load_error is not None or self.state is None:
            return {
                "sessionStatus": "EXPIRED"
                if self.load_error and self.load_error.code == "chat_session_expired"
                else "UNAVAILABLE"
                if self.load_error
                else "NOT_PRESENT"
            }
        context, pending = self.state.context, self.state.pending_clarification
        return {
            "sessionStatus": "AVAILABLE",
            "stateVersion": self.state.state_version,
            "candidateCount": len(context.candidate_ids),
            "scopeCount": len(context.scope_ids),
            "selectedProductPresent": context.selected_product_id is not None,
            "selectedShadePresent": bool(context.shade_selections),
            "optionScopeCount": len(context.option_scope or []),
            "filters": context.filters.model_dump(
                mode="json",
                exclude_none=True,
                exclude={"query", "unsupported_conditions", "ingredient_conditions"},
            ),
            "ingredientConditionCount": len(context.filters.ingredient_conditions),
            "pendingQuestionPresent": pending is not None,
            "pendingSlot": pending.missing_slot if pending else None,
            "catalogRevalidationRequired": bool(
                context.candidate_ids
                or context.scope_ids
                or context.selected_product_id
                or context.option_scope
                or context.shade_selections
            ),
        }


def chat_request_identity(incoming, owner):
    ref = incoming.chat_context.session if incoming.chat_context else None
    fingerprint = sha256(
        json.dumps(
            incoming.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    request_id = incoming.request_id or uuid5(
        NAMESPACE_URL,
        f"{owner}:{ref.session_id if ref else 'bootstrap'}:{fingerprint}",
    )
    return request_id, fingerprint


async def read_chat_session(
    incoming: ChatRequest,
    owner: str | None,
    repo: ChatSessionRepository,
    *,
    owner_access=legacy_owner_access,
) -> ChatSessionPreflight:
    """Preserve legacy replay/version/fallback semantics and existing owner controls."""
    if not owner or not owner.startswith(("user:", "guest:")):
        raise ApiError(401, "Chat principal required", "chat_session_owner_required")
    owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
    ref = incoming.chat_context.session if incoming.chat_context else None
    request_id, fingerprint = chat_request_identity(incoming, owner)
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
    else:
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
                legacy_empty = {sha256(b"enabled:").hexdigest(), sha256(b"disabled").hexdigest()}
                if (
                    state.memory_generation is not None
                    or incoming._memory_generation not in legacy_empty
                ):
                    raise ApiError(410, "Chat session expired", "chat_session_expired")
        except ApiError as exc:
            if exc.code == "chat_session_expired" and incoming._g7_execution is not None:
                if incoming.clarification_id is not None:
                    raise
                state, ref, load_error = None, None, exc
                await repo.check_new_request(owner, request_id)
            elif (
                incoming.locale == "ko" and get_settings().g1_supervisor_enabled
            ) or exc.code not in {"chat_session_unavailable", "chat_session_expired"}:
                raise
            else:
                load_error = exc
        if state:
            if state.last_request_id == request_id:
                if state.last_fingerprint != fingerprint:
                    raise ApiError(409, "Request ID content changed", "chat_request_conflict")
                return ChatSessionPreflight(
                    owner_id,
                    conversation_id,
                    request_id,
                    fingerprint,
                    ref,
                    state,
                    load_error,
                    True,
                )
            if ref.state_version != state.state_version or ref.result_set_id != state.result_set_id:
                raise ApiError(409, "Chat result set changed", "chat_session_conflict")
    return ChatSessionPreflight(
        owner_id,
        conversation_id,
        request_id,
        fingerprint,
        ref,
        state,
        load_error,
    )
