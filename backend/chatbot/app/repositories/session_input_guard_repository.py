"""Atomic Redis Guard reservation/terminal storage; callers retain owner/source fences.

Normal beauty snapshots share one transaction with their control record. Semantic
qualification and route activation remain separate. Guard records store no token or user text.
"""

import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from redis.exceptions import RedisError, WatchError

from app.core.errors import ApiError
from app.schemas.chat import (
    ArAckRequest,
    ArControlProposal,
    ChatResponse,
    ChatSessionState,
    RecentChatMessage,
)
from app.schemas.input_guard import parse_guard_receipt, safety_state_fingerprint
from app.schemas.input_guard_ar_source import (
    AR_SELECTION_ZONES,
    GuardArStateReport,
    registered_selection,
)
from app.schemas.input_guard_qualification import (
    GuardDispatch,
    GuardExecutionV4,
    GuardSafetyMutationBatch,
)
from app.schemas.input_guard_review import GuardBinding, GuardSafetyMutation
from app.schemas.input_guard_session_cache import (
    SessionGuardArAcknowledgement,
    SessionGuardArReply,
    SessionGuardCachedResponse,
)
from app.schemas.input_guard_support import GuardSupportReceiptV6, pending_support
from app.schemas.session_input_guard import (
    InputGuardMarker,
    SessionGuardNormalResult,
    SessionGuardRef,
    SessionGuardRequest,
    SessionGuardScope,
    SessionGuardStandaloneResult,
    session_safety_sources,
)


def _conflict(code="guard_request_conflict"):
    return ApiError(409, "Guard request changed or is already active", code)


def _expired():
    return ApiError(410, "Guard context expired; start a new conversation", "guard_context_expired")


_EXECUTION_FAILURE_ERRORS = {
    "upstream_error": (502, "Chatbot is temporarily unavailable"),
    "invalid_llm_response": (502, "Invalid AR interpretation"),
    "chatbot_unavailable": (503, "Chatbot is temporarily unavailable"),
    "consultation_timeout": (503, "Consultation did not complete"),
    "consultation_cancelled": (503, "Consultation did not complete"),
    "compound_plan_timeout": (504, "Consultation planning timed out"),
    "consultation_plan_invalid": (422, "Consultation plan could not be validated"),
    "chat_catalog_changed": (422, "Catalog candidates changed; search again"),
    "invalid_chat_selection": (422, "Invalid chat selection"),
    "catalog_unavailable": (503, "Catalog is unavailable"),
    "consultation_budget_exceeded": (503, "Consultation execution limit reached"),
    "conversation_needs_revalidation": (409, "Conversation selection needs revalidation"),
    "consultation_state_transition_required": (409, "Stored context requires revalidation"),
    "consultation_context_conflict": (409, "Consultation execution needs revalidation"),
    "chat_clarification_conflict": (409, "Clarification changed"),
}


def is_known_execution_failure(error: ApiError) -> bool:
    # Storage and acknowledgement errors fall outside the confirmed execution failures.
    failure = _EXECUTION_FAILURE_ERRORS.get(error.code)
    return failure is not None and failure[0] == error.status


def execution_failure_error(code):
    failure = _EXECUTION_FAILURE_ERRORS.get(code)
    if failure is None:
        raise ValueError("Invalid normal execution failure")
    status, message = failure
    return ApiError(status, message, code)


@dataclass(frozen=True)
class SessionGuardReservation:
    reference: SessionGuardRef = field(repr=False)
    request: SessionGuardRequest = field(repr=False)
    replay: bool = False


class SessionInputGuardRepository:
    def __init__(self, client, ttl_seconds: int = 600):
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 600:
            raise ValueError("Invalid Guard session TTL")
        self.client, self.ttl_seconds = client, ttl_seconds

    @staticmethod
    def scope_key(owner, scope_id):
        return f"vishue:chat:guard:scope:{sha256(owner.encode()).hexdigest()}:{scope_id}"

    @staticmethod
    def request_key(owner, request_id):
        return f"vishue:chat:guard:request:{sha256(owner.encode()).hexdigest()}:{request_id}"

    @classmethod
    def replacement_key(cls, owner, scope_id, request_id):
        return f"{cls.scope_key(owner, scope_id)}:replace:{request_id}"

    @staticmethod
    def response_key(owner, request_id):
        return f"vishue:chat:guard:response:{sha256(owner.encode()).hexdigest()}:{request_id}"

    @staticmethod
    def ar_ack_key(owner, request_id):
        return f"vishue:chat:guard:ar-ack:{sha256(owner.encode()).hexdigest()}:{request_id}"

    @staticmethod
    def ar_reply_key(owner, request_id):
        return f"vishue:chat:guard:ar-reply:{sha256(owner.encode()).hexdigest()}:{request_id}"

    @staticmethod
    def ar_state_key(owner, scope_id):
        return f"vishue:chat:guard:ar-state:{sha256(owner.encode()).hexdigest()}:{scope_id}"

    async def register_ar_state(self, owner, reference, ar_session_id, context, selections):
        """One monotonic report per scope; caller validates Catalog under owner fences."""
        self._available()
        scope_key = self.scope_key(owner, reference.session_id)
        key = self.ar_state_key(owner, reference.session_id)
        try:
            async with self.client.pipeline(transaction=True) as pipe:
                await pipe.watch(scope_key, key)
                raw_scope = await pipe.get(scope_key)
                if raw_scope is None:
                    raise _expired()
                scope = SessionGuardScope.model_validate_json(raw_scope)
                self._authorized(scope, reference, owner, int(time.time()))
                if scope.version != reference.version or scope.active_request_id is not None:
                    raise _conflict()
                await self._validate_pending_sources(pipe, scope)
                previous_raw = await pipe.get(key)
                previous = (
                    GuardArStateReport.model_validate_json(previous_raw)
                    if previous_raw is not None
                    else None
                )
                if previous is not None:
                    if (
                        previous.owner_id != owner
                        or previous.scope_id != scope.session_id
                        or previous.ar_session_id != ar_session_id
                        or previous.expires_at > scope.expires_at
                        or context.state_version < previous.context.state_version
                        or context.state_version == previous.context.state_version
                        and any(
                            registered_selection(context, zone)
                            != registered_selection(previous.context, zone)
                            for zone in AR_SELECTION_ZONES
                        )
                    ):
                        raise _conflict("ar_source_conflict")
                    if (
                        context == previous.context
                        and tuple(selections) == previous.catalog_selections
                        and previous.expires_at > int(time.time())
                    ):
                        return previous.reference()
                report = GuardArStateReport(
                    owner_id=owner,
                    scope_id=scope.session_id,
                    ar_session_id=ar_session_id,
                    revision=previous.revision + 1 if previous else 1,
                    expires_at=scope.expires_at,
                    context=context,
                    catalog_selections=tuple(selections),
                )
                pipe.multi()
                pipe.set(key, report.model_dump_json(), exat=report.expires_at)
                if await pipe.execute() != [True]:
                    raise ValueError("AR source write unconfirmed")
                return report.reference()
        except WatchError as exc:
            raise _conflict("ar_source_conflict") from exc
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR source unavailable", "guard_storage_unavailable") from exc

    async def read_ar_state(self, owner, reference, source, context, request_id):
        """Bind the exact report; callers still recheck controls and Catalog before execution."""
        scope = await self.read_scope(owner, reference, request_id)
        try:
            raw = await self.client.get(self.ar_state_key(owner, scope.session_id))
            if raw is None:
                raise _expired()
            report = GuardArStateReport.model_validate_json(raw)
            if report.expires_at <= int(time.time()):
                raise _expired()
            if (
                report.owner_id != owner
                or report.scope_id != scope.session_id
                or report.expires_at > scope.expires_at
                or report.reference() != source
                or report.context != context
            ):
                raise _conflict("ar_source_conflict")
            if await self.read_scope(owner, reference, request_id) != scope:
                raise _conflict()
            return report
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR source unavailable", "guard_storage_unavailable") from exc

    async def expired_ar_source_without_request(self, owner, reference, source, request_id):
        """Certify only a fenced, pre-admission expiry; the request CAS still chooses one body."""
        if source.expires_at > int(time.time()):
            return False
        await self.read_scope(owner, reference, request_id)
        try:
            return await self.client.get(self.request_key(owner, request_id)) is None
        except (RedisError, OSError) as exc:
            raise ApiError(503, "AR source unavailable", "guard_storage_unavailable") from exc

    async def acknowledge_ar(self, owner: str, ack: ArAckRequest) -> None:
        """Store no text/token; replays never extend TTL or change scope/history/state."""
        self._available()
        ack = ArAckRequest.model_validate(ack.model_dump(mode="json"))
        ref = ack.guard_context
        if ref is None:
            raise ValueError("Guarded AR acknowledgement requires its proposal reference")
        scope_key = self.scope_key(owner, ref.session_id)
        request_key = self.request_key(owner, ack.request_id)
        response_key = self.response_key(owner, ack.request_id)
        ack_key = self.ar_ack_key(owner, ack.request_id)
        try:
            async with self.client.pipeline(transaction=True) as pipe:
                await pipe.watch(scope_key, request_key, response_key, ack_key)
                raw = await pipe.get(scope_key)
                if raw is None:
                    raise _expired()
                scope = SessionGuardScope.model_validate_json(raw)
                self._authorized(scope, ref, owner, int(time.time()))
                if ref.version > scope.version:
                    raise _conflict()
                cache = await self._cached_normal(pipe, scope, ack.request_id)
                record = SessionGuardRequest.model_validate_json(await pipe.get(request_key))
                if record.completed_version != ref.version or record.expires_at != ref.expires_at:
                    raise _conflict()
                result = cache.response.ar_result
                proposal = result.action_proposal if result is not None else None
                if (
                    result is None
                    or result.request_id != ack.request_id
                    or proposal is None
                    or proposal.command_id != ack.command_id
                ):
                    raise ApiError(404, "AR proposal not found", "ar_proposal_not_found")
                if cache.ar_source is not None and ack.session_id != cache.ar_source.ar_session_id:
                    raise ApiError(409, "AR session changed", "ar_ack_conflict")
                if isinstance(proposal, ArControlProposal) and proposal.session_id not in (
                    None,
                    ack.session_id,
                ):
                    raise ApiError(409, "AR session changed", "ar_ack_conflict")
                if not ack.validates_intensity_change(proposal):
                    raise ApiError(422, "Invalid confirmed adjustment", "invalid_ar_result")
                report = SessionGuardArAcknowledgement(
                    binding=cache.binding,
                    response_fingerprint=self._cache_fingerprint(cache),
                    outcome=ack.model_copy(update={"guard_context": None}, deep=True),
                )
                previous = await pipe.get(ack_key)
                if previous is not None:
                    if SessionGuardArAcknowledgement.model_validate_json(previous) != report:
                        raise ApiError(409, "AR result already recorded", "ar_ack_conflict")
                    return
                expires_at = min(scope.expires_at, record.expires_at)
                if expires_at <= int(time.time()):
                    raise _expired()
                pipe.multi()
                pipe.set(ack_key, report.model_dump_json(), exat=expires_at)
                if await pipe.execute() != [True]:
                    raise ApiError(
                        503,
                        "AR acknowledgement unconfirmed",
                        "guard_storage_unavailable",
                    )
        except WatchError as exc:
            raise _conflict() from exc
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(
                503,
                "AR acknowledgement unavailable",
                "guard_storage_unavailable",
            ) from exc

    @staticmethod
    def _cache_fingerprint(cache):
        return sha256(
            json.dumps(
                cache.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()

    async def _cached_normal(self, client, scope, request_id):
        raw = await client.get(self.request_key(scope.owner_id, request_id))
        cached = await client.get(self.response_key(scope.owner_id, request_id))
        if raw is None or cached is None:
            raise _expired()
        record = SessionGuardRequest.model_validate_json(raw)
        cache = SessionGuardCachedResponse.model_validate_json(cached)
        result = record.normal_result
        if (
            record.phase != "NORMAL"
            or not isinstance(result, (SessionGuardStandaloneResult, SessionGuardNormalResult))
            or result.execution is None
            or record.binding != cache.binding
            or record.binding.owner_id != scope.owner_id
            or record.binding.scope_id != scope.session_id
            or record.binding.request_id != request_id
            or record.completed_version > scope.version
            or record.expires_at <= int(time.time())
            or result.response_fingerprint
            != (
                self._cache_fingerprint(cache)
                if isinstance(result, SessionGuardStandaloneResult)
                else sha256(
                    json.dumps(
                        cache.response.model_dump(mode="json"),
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode()
                ).hexdigest()
            )
            or result.execution.input_text_fingerprint
            != sha256(cache.user_text.encode()).hexdigest()
        ):
            raise ValueError("Normal cache proof or source mismatch")
        if result.execution.decision == "ALLOW_WITH_CAUTION":
            cache._caution_execution = result.execution
        return cache

    async def normal_history(self, scope):
        try:
            history = []
            for request_id in scope.response_sources:
                request = await self.client.get(self.request_key(scope.owner_id, request_id))
                cached = await self.client.get(self.response_key(scope.owner_id, request_id))
                if request is None and cached is None:
                    history.clear()
                    continue
                history.append(await self._cached_normal(self.client, scope, request_id))
            return tuple(history)
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(
                503,
                "Guard normal source unavailable",
                "guard_storage_unavailable",
            ) from exc

    async def normal_domain_history(self, scope, state, recent_messages, *, pending_shade):
        """Recover the last domain turn without treating the client transcript as authority."""
        pending = state.pending_clarification
        now = int(time.time())
        if (
            state.expires_at <= now
            or state.owner != scope.owner_id
            or state.conversation_id is not None
            or state.memory_epoch is not None
            or state.memory_generation is not None
            or state.last_response.get("applied_memories")
            or state.last_response.get("appliedMemories")
            or state.last_response.get("memory_proposal")
            or state.last_response.get("memoryProposal")
        ):
            return ()
        if pending_shade and (
            pending is None
            or pending.missing_slot != "shade"
            or pending.created_request_id != state.last_request_id
            or pending.created_state_version != state.state_version
            or pending.expires_at <= now
            or pending.result_set_id != state.result_set_id
            or pending.product_id is None
            or pending.product_id != state.context.selected_product_id
        ):
            return ()
        try:
            raw = await self.client.get(self.request_key(scope.owner_id, state.last_request_id))
            if raw is None:
                return ()
            record = SessionGuardRequest.model_validate_json(raw)
            bound, result = record.binding, record.normal_result
            if (
                record.phase != "NORMAL"
                or not isinstance(result, SessionGuardNormalResult)
                or result.execution is None
                or result.action != "ALLOW"
                or bound.owner_id != scope.owner_id
                or bound.scope_id != scope.session_id
                or bound.request_id != state.last_request_id
                or bound.input_fingerprint != state.last_fingerprint
                or result.execution.binding != bound
                or record.completed_version > scope.version
                or record.expires_at <= now
                or result.domain_session_id != state.session_id
                or result.domain_state_version != state.state_version
                or result.domain_token_hash != state.token_hash
            ):
                return ()
            response_hash = sha256(
                json.dumps(
                    state.last_response, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
            ).hexdigest()
            if not hmac.compare_digest(response_hash, result.response_fingerprint):
                return ()
            question = next(
                (
                    item.text
                    for item in recent_messages
                    if item.role == "user"
                    and hmac.compare_digest(
                        sha256(item.text.encode()).hexdigest(),
                        result.execution.input_text_fingerprint,
                    )
                ),
                None,
            )
            answer = state.last_response.get("answer")
            if question is None or not isinstance(answer, str) or not 1 <= len(answer) <= 2000:
                return ()
            return (
                RecentChatMessage(id=f"{bound.request_id}:user", role="user", text=question),
                RecentChatMessage(
                    id=f"{bound.request_id}:assistant", role="assistant", text=answer
                ),
            )
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(
                503, "Guard normal source unavailable", "guard_storage_unavailable"
            ) from exc

    async def ar_feedback_source(self, owner, body):
        """Resolve the exact latest guarded proposal and its first recorded outcome."""
        ref = body.guard_context
        scope = await self.read_scope(owner, ref, body.request_id)
        if scope.active_request_id is not None or pending_support(scope.safety):
            raise _conflict("ar_feedback_unavailable")
        try:
            cache = await self._cached_normal(self.client, scope, body.request_id)
            record = SessionGuardRequest.model_validate_json(
                await self.client.get(self.request_key(owner, body.request_id)),
            )
            if record.completed_version != ref.version or record.expires_at != ref.expires_at:
                raise _conflict("ar_feedback_unavailable")
            result = cache.response.ar_result
            proposal = result.action_proposal if result is not None else None
            if (
                not isinstance(proposal, ArControlProposal)
                or proposal.command_id != body.command_id
                or cache.ar_source is None
                or cache.user_text != body.message
            ):
                raise ApiError(404, "AR proposal not found", "ar_proposal_not_found")
            raw = await self.client.get(self.ar_ack_key(owner, body.request_id))
            if raw is None:
                raise _conflict("ar_ack_pending")
            report = SessionGuardArAcknowledgement.model_validate_json(raw)
            if (
                report.binding != cache.binding
                or report.response_fingerprint != self._cache_fingerprint(cache)
                or report.outcome.command_id != body.command_id
                or report.outcome.session_id != cache.ar_source.ar_session_id
            ):
                raise ValueError("AR feedback source changed")
            if await self.read_scope(owner, ref, body.request_id) != scope:
                raise _conflict("ar_feedback_unavailable")
            return cache.binding, proposal, report.outcome
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR feedback unavailable", "guard_storage_unavailable") from exc

    async def reserve_ar_reply(self, binding, expires_at):
        self._available()
        key = self.ar_reply_key(binding.owner_id, binding.request_id)
        ttl = expires_at - int(time.time())
        if ttl <= 0:
            raise _expired()
        reply = SessionGuardArReply(binding=binding, nonce=uuid4().hex)
        try:
            claimed = await self.client.set(key, reply.model_dump_json(), ex=ttl, nx=True)
            if claimed is True:
                return reply, True
            current = SessionGuardArReply.model_validate_json(await self.client.get(key))
            if current.binding != binding:
                raise ValueError("AR reply binding changed")
            return current, False
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR reply unavailable", "guard_storage_unavailable") from exc

    async def complete_ar_reply(self, reservation, answer, expires_at):
        binding = reservation.binding
        key = self.ar_reply_key(binding.owner_id, binding.request_id)
        try:
            completed = SessionGuardArReply(
                binding=binding,
                nonce=reservation.nonce,
                answer=answer,
            )
            async with self.client.pipeline(transaction=True) as pipe:
                await pipe.watch(key)
                current = SessionGuardArReply.model_validate_json(await pipe.get(key))
                if current != reservation or expires_at <= int(time.time()):
                    raise _conflict("ar_feedback_unavailable")
                pipe.multi()
                pipe.set(key, completed.model_dump_json(), exat=expires_at)
                if await pipe.execute() != [True]:
                    raise ValueError("AR reply write unconfirmed")
        except WatchError as exc:
            raise _conflict("ar_feedback_unavailable") from exc
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "AR reply unavailable", "guard_storage_unavailable") from exc

    async def ar_acknowledgements(self, owner, reference, request_id):
        """Read reports bound to eligible proposals; absence is unknown, not application proof.

        Callers must bind these reports into their source snapshot and recheck it before I/O.
        This reader neither verifies current device state nor grants Guard/AR execution.
        """
        scope = await self.read_scope(owner, reference, request_id)
        reports = []
        try:
            for cache in await self.normal_history(scope):
                result = cache.response.ar_result
                if result is None or result.action_proposal is None:
                    continue
                raw = await self.client.get(self.ar_ack_key(owner, cache.binding.request_id))
                if raw is None:
                    continue
                report = SessionGuardArAcknowledgement.model_validate_json(raw)
                if (
                    report.binding != cache.binding
                    or report.response_fingerprint != self._cache_fingerprint(cache)
                    or result.request_id != cache.binding.request_id
                    or report.outcome.command_id != result.action_proposal.command_id
                ):
                    raise ValueError("AR acknowledgement source changed")
                reports.append(report)
            if await self.read_scope(owner, reference, request_id) != scope:
                raise _conflict()
            return tuple(reports)
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(
                503,
                "AR acknowledgement source unavailable",
                "guard_storage_unavailable",
            ) from exc

    def _available(self):
        if self.client is None:
            raise ApiError(503, "Guard storage unavailable", "guard_storage_unavailable")

    async def create_scope(self, owner: str) -> SessionGuardRef:
        """Mint an empty scope before receiving user text; never persist the capability."""
        self._available()
        if (
            not isinstance(owner, str)
            or len(owner) > 128
            or not owner.startswith(("user:", "guest:"))
        ):
            raise ValueError("Expected a server principal")
        token, scope_id = secrets.token_urlsafe(32), uuid4()
        scope = SessionGuardScope(
            session_id=scope_id,
            owner_id=owner,
            token_hash=sha256(token.encode()).hexdigest(),
            expires_at=int(time.time()) + self.ttl_seconds,
        )
        key = self.scope_key(owner, scope_id)
        try:
            async with self.client.pipeline(transaction=True) as pipe:
                await pipe.watch(key)
                if await pipe.get(key) is not None:
                    raise _conflict()
                pipe.multi()
                pipe.set(key, scope.model_dump_json(), exat=scope.expires_at)
                if await pipe.execute() != [True]:
                    raise ApiError(503, "Guard write unconfirmed", "guard_storage_unavailable")
            return SessionGuardRef(
                session_id=scope_id,
                session_token=token,
                version=0,
                expires_at=scope.expires_at,
            )
        except (RedisError, OSError) as exc:
            raise ApiError(503, "Guard storage unavailable", "guard_storage_unavailable") from exc

    @staticmethod
    def _authorized(scope, reference, owner, now):
        if (
            scope.owner_id != owner
            or scope.session_id != reference.session_id
            or not hmac.compare_digest(
                scope.token_hash,
                sha256(reference.session_token.encode()).hexdigest(),
            )
        ):
            raise ApiError(403, "Guard context access denied", "guard_context_forbidden")
        if scope.expires_at <= now:
            raise _expired()

    @staticmethod
    async def _write(pipe, scope_key, scope, request_key, request, now, extra_values=()):
        deadline_ms = request.dispatch.deadline_ms if request.dispatch is not None else None
        if (
            request.phase == "NORMAL"
            and request.execution_deadline_ms is not None
            and request.normal_result is not None
            and request.normal_result.execution is not None
        ):
            deadline_ms = request.execution_deadline_ms
        if (
            request.dispatch is not None
            and int(time.time() * 1000) >= deadline_ms
            and request.phase != "FAILED"
            and not (
                request.phase == "TERMINAL"
                and request.receipt is not None
                and (
                    request.receipt.get("contractVersion") == 5
                    and request.receipt.get("failureStage") == "DEADLINE"
                    or request.receipt.get("contractVersion") == 6
                    and request.receipt.get("timedOutAtMs") is not None
                )
            )
        ):
            raise _conflict()
        pipe.multi()
        pipe.set(scope_key, scope.model_dump_json(), exat=scope.expires_at)
        pipe.set(request_key, request.model_dump_json(), exat=request.expires_at)
        for key, value, ttl in extra_values:
            pipe.set(key, value, ex=ttl)
        if await pipe.execute() != [True] * (2 + len(extra_values)):
            raise ApiError(503, "Guard write unconfirmed", "guard_storage_unavailable")

    async def read_scope(self, owner, reference, request_id):
        """Read authenticated safety controls without renewing TTL or granting execution."""
        self._available()
        reference = SessionGuardRef.model_validate(reference.model_dump(mode="json"))
        try:
            raw = await self.client.get(self.scope_key(owner, reference.session_id))
            if raw is None:
                raise _expired()
            scope = SessionGuardScope.model_validate_json(raw)
            self._authorized(scope, reference, owner, int(time.time()))
            if scope.version != reference.version or scope.active_request_id not in (
                None,
                request_id,
            ):
                raise _conflict()
            await self._validate_pending_sources(self.client, scope)
            return scope
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard context unavailable", "guard_storage_unavailable") from exc

    async def _validate_pending_sources(self, client, scope):
        for pending in pending_support(scope.safety):
            raw = await client.get(self.request_key(scope.owner_id, pending.source_request_id))
            if raw is None:
                raise ValueError("Missing pending support source")
            source = SessionGuardRequest.model_validate_json(raw)
            if (
                source.phase != "TERMINAL"
                or source.binding.owner_id != scope.owner_id
                or source.binding.scope_id != scope.session_id
                or source.completed_version > scope.version
            ):
                raise ValueError("Invalid pending support source")
            receipt = parse_guard_receipt(source.receipt)
            if (
                not isinstance(receipt, GuardSupportReceiptV6)
                or receipt.pending_control(pending.recorded_at) != pending
            ):
                raise ValueError("Pending support source mismatch")

    async def read_reserved_dispatch(self, reservation):
        bound = reservation.request.binding
        scope = await self.read_scope(bound.owner_id, reservation.reference, bound.request_id)
        try:
            raw = await self.client.get(self.request_key(bound.owner_id, bound.request_id))
            current = SessionGuardRequest.model_validate_json(raw)
            if (
                scope.active_request_id != bound.request_id
                or current.binding != bound
                or current.nonce != reservation.request.nonce
                or current.base_version != scope.version
                or current.dispatch is None
                # A started ledger remains RESERVED until its first role claim.
                or current.phase not in {"RESERVED", "DISPATCHED", "UNCERTAIN"}
            ):
                raise _conflict()
            return SessionGuardReservation(reservation.reference, current)
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "Guard dispatch unavailable", "guard_storage_unavailable") from exc

    async def reserve(
        self,
        binding: GuardBinding,
        reference: SessionGuardRef | None,
        *,
        deadline: int,
        execution_deadline_ms: int | None = None,
    ) -> SessionGuardReservation:
        """Only one reservation wins; expired leases never grant takeover rights."""
        self._available()
        binding = GuardBinding.model_validate(binding.model_dump(mode="json"))
        now = int(time.time())
        if (
            binding.scope_kind != "session"
            or not binding.owner_id.startswith(("user:", "guest:"))
            or type(deadline) is not int
            or deadline <= now
            or (reference is not None and reference.session_id != binding.scope_id)
        ):
            raise ValueError("Invalid session reservation")
        sk = self.scope_key(binding.owner_id, binding.scope_id)
        rk = self.request_key(binding.owner_id, binding.request_id)
        try:
            async with self.client.pipeline(transaction=True) as pipe:
                await pipe.watch(sk, rk)
                raw_scope, raw_request = await pipe.get(sk), await pipe.get(rk)
                if raw_scope is None:
                    if reference is not None:
                        raise _expired()
                    if raw_request is not None:
                        raise _conflict("guard_context_required")
                    token = secrets.token_urlsafe(32)
                    scope = SessionGuardScope(
                        session_id=binding.scope_id,
                        owner_id=binding.owner_id,
                        token_hash=sha256(token.encode()).hexdigest(),
                        expires_at=now + self.ttl_seconds,
                    )
                    reference = SessionGuardRef(
                        session_id=scope.session_id,
                        session_token=token,
                        version=0,
                        expires_at=scope.expires_at,
                    )
                else:
                    scope = SessionGuardScope.model_validate_json(raw_scope)
                    if reference is None:
                        raise _conflict("guard_context_required")
                    self._authorized(scope, reference, binding.owner_id, now)
                now = int(time.time())
                self._authorized(scope, reference, binding.owner_id, now)
                if raw_request is not None:
                    old = SessionGuardRequest.model_validate_json(raw_request)
                    if old.phase not in {"TERMINAL", "NORMAL"}:
                        if old.binding != binding:
                            raise _conflict()
                        raise _conflict("guard_request_in_progress")
                    if old.expires_at <= now:
                        raise _expired()
                    if any(
                        getattr(old.binding, name) != getattr(binding, name)
                        for name in (
                            "owner_id",
                            "scope_kind",
                            "scope_id",
                            "request_id",
                            "input_fingerprint",
                        )
                    ):
                        raise _conflict()
                    return SessionGuardReservation(
                        reference.model_copy(
                            update={"version": old.completed_version, "expires_at": old.expires_at}
                        ),
                        old,
                        True,
                    )
                if scope.active_request_id is not None or reference.version != scope.version:
                    raise _conflict()
                if deadline <= now:
                    raise _conflict()
                if deadline >= scope.expires_at:
                    raise _expired()
                record = SessionGuardRequest(
                    binding=binding,
                    nonce=uuid4(),
                    deadline=deadline,
                    execution_deadline_ms=execution_deadline_ms,
                    expires_at=scope.expires_at,
                    base_version=scope.version,
                )
                scope.active_request_id = binding.request_id
                await self._write(pipe, sk, scope, rk, record, now)
                return SessionGuardReservation(reference, record)
        except WatchError as exc:
            raise _conflict() from exc
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard storage unavailable", "guard_storage_unavailable") from exc

    async def request_replacement(self, owner, reference, request_id, replacement_request_id=None):
        """Register intent without changing a safety decision or the active session version."""
        self._available()
        sk = self.scope_key(owner, reference.session_id)
        rk = self.request_key(owner, request_id)
        key = self.replacement_key(owner, reference.session_id, request_id)
        if replacement_request_id == request_id:
            raise _conflict()
        intent = str(replacement_request_id) if replacement_request_id is not None else "1"
        for _ in range(3):
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(sk, rk, key)
                    raw = await pipe.get(sk)
                    if raw is None:
                        raise _expired()
                    scope = SessionGuardScope.model_validate_json(raw)
                    now = int(time.time())
                    self._authorized(scope, reference, owner, now)
                    raw_request = await pipe.get(rk)
                    if raw_request is not None:
                        request = SessionGuardRequest.model_validate_json(raw_request)
                        if request.binding.scope_id != scope.session_id:
                            raise _conflict()
                        if request.phase in {"TERMINAL", "NORMAL", "FAILED"}:
                            return "settled"
                    if reference.version != scope.version or scope.active_request_id not in (
                        None,
                        request_id,
                    ):
                        raise _conflict()
                    pending = await pipe.get(key)
                    if pending is not None:
                        if pending != intent:
                            raise _conflict()
                        return "pending"
                    pipe.multi()
                    pipe.set(key, intent, exat=scope.expires_at)
                    if await pipe.execute() != [True]:
                        raise ApiError(503, "Guard write unconfirmed", "guard_storage_unavailable")
                    return "pending"
            except WatchError:
                continue
            except (RedisError, OSError, ValueError) as exc:
                raise ApiError(
                    503, "Guard storage unavailable", "guard_storage_unavailable"
                ) from exc
        raise _conflict()

    async def verify_replacement_text(self, scope, request_id, replacement):
        """Read only a digest-bound, owned ALLOW input for the intended successor request."""
        owner, scope_id = scope.owner_id, scope.session_id
        previous_id = replacement.previous_request_id
        try:
            target = await self.client.get(self.replacement_key(owner, scope_id, previous_id))
            if target != str(request_id):
                raise _conflict()
            raw = await self.client.get(self.request_key(owner, previous_id))
            if raw is None:
                raise _conflict()
            record = SessionGuardRequest.model_validate_json(raw)
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard storage unavailable", "guard_storage_unavailable") from exc
        if (
            record.binding.owner_id != owner
            or record.binding.scope_id != scope_id
            or record.binding.request_id != previous_id
            or record.base_version != scope.version
            or record.expires_at <= int(time.time())
            or record.phase != "FAILED"
            or record.execution_failure != "consultation_cancelled"
            or not hmac.compare_digest(
                record.cancelled_input_fingerprint or "",
                sha256(replacement.previous_text.encode()).hexdigest(),
            )
        ):
            raise _conflict()
        return replacement.previous_text

    async def lookup_completed(self, owner, request_id, input_fingerprint, reference):
        """Before context restoration, replay only an authenticated exact-input stored result."""
        self._available()
        try:
            raw_scope = await self.client.get(self.scope_key(owner, reference.session_id))
            if raw_scope is None:
                raise _expired()
            scope = SessionGuardScope.model_validate_json(raw_scope)
            self._authorized(scope, reference, owner, int(time.time()))
            raw_request = await self.client.get(self.request_key(owner, request_id))
            if raw_request is None:
                return None
            record = SessionGuardRequest.model_validate_json(raw_request)
            now = int(time.time())
            self._authorized(scope, reference, owner, now)
            if record.expires_at <= now:
                raise _expired()
            bound = record.binding
            if (
                bound.owner_id != owner
                or bound.request_id != request_id
                or bound.scope_id != reference.session_id
                or bound.input_fingerprint != input_fingerprint
            ):
                raise _conflict()
            if record.phase == "FAILED":
                raise execution_failure_error(record.execution_failure)
            if record.phase not in {"NORMAL", "TERMINAL"}:
                raise _conflict("guard_request_in_progress")
            return SessionGuardReservation(
                reference.model_copy(
                    update={
                        "version": record.completed_version,
                        "expires_at": record.expires_at,
                    }
                ),
                record,
                True,
            )
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard replay unavailable", "guard_storage_unavailable") from exc

    async def load_normal_response(self, reservation, domain_repo):
        """Use the existing last-response cache; never restore an old domain state on replay."""
        if not reservation.replay or domain_repo.client is not self.client:
            raise _conflict()
        bound = reservation.request.binding
        current = await self.lookup_completed(
            bound.owner_id,
            bound.request_id,
            bound.input_fingerprint,
            reservation.reference,
        )
        if (
            current is None
            or current.request != reservation.request
            or current.request.phase != "NORMAL"
        ):
            raise _conflict()
        result = current.request.normal_result
        try:
            if isinstance(result, SessionGuardStandaloneResult):
                scope = SessionGuardScope.model_validate_json(
                    await self.client.get(
                        self.scope_key(bound.owner_id, bound.scope_id),
                    )
                )
                self._authorized(scope, current.reference, bound.owner_id, int(time.time()))
                cached = await self._cached_normal(self.client, scope, bound.request_id)
                response = cached.response.model_copy(deep=True)
                response.guard_context = current.reference
                response.input_guard = InputGuardMarker(
                    decision=result.action,
                    context_eligible=True,
                )
                return response
            raw = await self.client.get(domain_repo.key(result.domain_session_id))
            pointer = await self.client.get(
                domain_repo.request_key(bound.owner_id, bound.request_id),
            )
            if raw is None:
                raise _expired()
            state = ChatSessionState.model_validate_json(raw)
            if (
                state.owner != bound.owner_id
                or state.session_id != result.domain_session_id
                or state.state_version != result.domain_state_version
                or state.last_request_id != bound.request_id
                or state.last_fingerprint != bound.input_fingerprint
                or state.token_hash != result.domain_token_hash
                or pointer != str(state.session_id)
                or state.expires_at <= int(time.time())
                or state.conversation_id is not None
            ):
                raise _conflict()
            if state.memory_epoch is not None or state.memory_generation is not None:
                raise ApiError(503, "Guard memory source unverified", "guard_context_unavailable")
            digest = sha256(
                json.dumps(
                    state.last_response,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode()
            ).hexdigest()
            if digest != result.response_fingerprint:
                raise _conflict()
            response = ChatResponse.model_validate(state.last_response)
            response.guard_context = current.reference
            response.input_guard = InputGuardMarker(decision=result.action, context_eligible=True)
            return response
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard response unavailable", "guard_storage_unavailable") from exc

    async def _change(
        self,
        reservation,
        change,
        *,
        domain=None,
        deadline_failure=False,
        cache=None,
        allow_replacement=False,
    ):
        self._available()
        if deadline_failure and domain is not None:
            raise ValueError("Deadline cleanup cannot write domain state")
        if cache is not None and deadline_failure:
            raise ValueError("Ambiguous normal cache completion")
        if reservation.replay:
            raise _conflict()
        expected, ref = reservation.request, reservation.reference
        binding, now = expected.binding, int(time.time())
        sk, rk = (
            self.scope_key(binding.owner_id, binding.scope_id),
            self.request_key(
                binding.owner_id,
                binding.request_id,
            ),
        )
        replacement = (
            self.replacement_key(binding.owner_id, binding.scope_id, binding.request_id)
            if allow_replacement
            else None
        )
        try:
            async with self.client.pipeline(transaction=True) as pipe:
                extra_keys = (
                    []
                    if domain is None
                    else [
                        domain[0].key(domain[1].session_id),
                        domain[0].request_key(domain[1].owner, domain[1].last_request_id),
                    ]
                )
                if cache is not None:
                    extra_keys.append(cache[0])
                if replacement is not None:
                    extra_keys.append(replacement)
                await pipe.watch(sk, rk, *extra_keys)
                if replacement is not None and await pipe.get(replacement):
                    raise execution_failure_error("consultation_cancelled")
                raw_scope, raw_request = await pipe.get(sk), await pipe.get(rk)
                if raw_scope is None or raw_request is None:
                    raise _expired()
                scope = SessionGuardScope.model_validate_json(raw_scope)
                record = SessionGuardRequest.model_validate_json(raw_request)
                pending_keys = [
                    self.request_key(scope.owner_id, p.source_request_id)
                    for p in pending_support(scope.safety)
                ]
                if pending_keys:
                    await pipe.watch(*pending_keys)
                    await self._validate_pending_sources(pipe, scope)
                live_sources = []
                for source_id in scope.response_sources:
                    await pipe.watch(
                        self.request_key(scope.owner_id, source_id),
                        self.response_key(scope.owner_id, source_id),
                    )
                    source_request = await pipe.get(self.request_key(scope.owner_id, source_id))
                    source_cache = await pipe.get(self.response_key(scope.owner_id, source_id))
                    if source_request is None and source_cache is None:
                        live_sources.clear()
                        continue
                    await self._cached_normal(pipe, scope, source_id)
                    live_sources.append(source_id)
                scope.response_sources = tuple(live_sources)
                now = int(time.time())
                self._authorized(scope, ref, binding.owner_id, now)
                if (
                    record.binding != binding
                    or record.nonce != expected.nonce
                    or record.base_version != scope.version
                    or scope.active_request_id != binding.request_id
                    or record.phase in {"TERMINAL", "NORMAL", "FAILED"}
                    or not deadline_failure
                    and (record.phase == "UNCERTAIN" or now >= record.deadline)
                ):
                    raise _conflict()
                extra_values = (
                    []
                    if domain is None
                    else await domain[0].prepare_commit(
                        pipe,
                        domain[1],
                        domain[2],
                    )
                )
                if cache is not None:
                    if await pipe.get(cache[0]) is not None:
                        raise _conflict()
                    extra_values.append((cache[0], cache[1], self.ttl_seconds))
                now = int(time.time())
                self._authorized(scope, ref, binding.owner_id, now)
                if now >= record.deadline and not deadline_failure:
                    raise _conflict()
                change(scope, record, now)
                scope = SessionGuardScope.model_validate(scope.model_dump(mode="json"))
                record = SessionGuardRequest.model_validate(record.model_dump(mode="json"))
                await self._write(pipe, sk, scope, rk, record, now, extra_values)
                return SessionGuardReservation(
                    ref.model_copy(
                        update={
                            "version": scope.version,
                            "expires_at": scope.expires_at,
                        }
                    ),
                    record,
                )
        except WatchError as exc:
            try:
                replaced = replacement is not None and await self.client.get(replacement)
            except (RedisError, OSError) as read_error:
                raise ApiError(
                    503, "Guard storage unavailable", "guard_storage_unavailable"
                ) from read_error
            if replaced:
                raise execution_failure_error("consultation_cancelled") from exc
            raise _conflict() from exc
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard storage unavailable", "guard_storage_unavailable") from exc

    async def start_guard_dispatch(self, reservation, *, question_version, deadline_ms):
        """Persist the question/deadline binding before any HTTP claim; never resume it."""

        def change(scope, record, now):
            if (
                record.phase != "RESERVED"
                or record.dispatch is not None
                or record.dispatched_providers
            ):
                raise _conflict("guard_provider_already_dispatched")
            record.dispatch = GuardDispatch(
                binding=record.binding,
                nonce=record.nonce,
                base_version=record.base_version,
                deadline_ms=deadline_ms,
                qualification_question_version=question_version,
            )
            if not time.time() * 1000 < record.dispatch.deadline_ms <= record.deadline * 1000:
                raise _conflict()

        return await self._change(reservation, change)

    async def mark_dispatch(self, reservation, provider):
        if provider not in {"decisions", "moderation", "qualification"}:
            raise ValueError("Unknown Guard provider")

        def change(scope, record, now):
            if record.dispatch is not None:
                record.dispatch = record.dispatch.claim(provider, int(time.time() * 1000))
            elif provider == "qualification":
                raise ValueError("Semantic dispatch requires durable execution ownership")
            if provider in record.dispatched_providers:
                raise _conflict("guard_provider_already_dispatched")
            if provider != "qualification":
                record.dispatched_providers.append(provider)
            record.phase = "DISPATCHED"

        return await self._change(reservation, change)

    async def acknowledge_dispatch(
        self,
        reservation,
        provider,
        request_id,
        *,
        succeeded,
        uncertain=False,
        error=None,
        metrics=None,
    ):
        def change(scope, record, now):
            if record.dispatch is None:
                raise ValueError("Missing durable execution ownership")
            record.dispatch = record.dispatch.acknowledge(
                provider,
                request_id,
                succeeded=succeeded,
                uncertain=uncertain,
                error=error,
                now_ms=int(time.time() * 1000),
                metrics=metrics,
            )

        return await self._change(reservation, change)

    async def validate_normal_reservation(
        self, reservation, *, expected_safety_fingerprint, allow_replacement=False
    ):
        """Read-only execution fence; caller still verifies owner and current domain source."""
        self._available()
        if reservation.replay:
            raise _conflict()
        expected, ref = reservation.request, reservation.reference
        binding = expected.binding
        try:
            raw_scope = await self.client.get(self.scope_key(binding.owner_id, binding.scope_id))
            raw_request = await self.client.get(
                self.request_key(binding.owner_id, binding.request_id),
            )
            if raw_scope is None or raw_request is None:
                raise _expired()
            scope = SessionGuardScope.model_validate_json(raw_scope)
            record = SessionGuardRequest.model_validate_json(raw_request)
            now = int(time.time())
            self._authorized(scope, ref, binding.owner_id, now)
            if (
                record.binding != binding
                or record.nonce != expected.nonce
                or record.base_version != scope.version
                or record.phase != "DISPATCHED"
                or scope.active_request_id != binding.request_id
                or now >= record.deadline
                or set(record.dispatched_providers) != {"decisions", "moderation"}
                or safety_state_fingerprint(scope.safety) != expected_safety_fingerprint
            ):
                raise _conflict()
            if pending_support(scope.safety):
                raise _conflict()
            if record.dispatch is not None and (
                record.dispatch.uncertain
                or int(time.time() * 1000)
                >= (record.execution_deadline_ms or record.dispatch.deadline_ms)
                or set(record.dispatch.answered) != {"decisions", "moderation", "qualification"}
                or expected.dispatch != record.dispatch
            ):
                raise _conflict()
            if allow_replacement and await self.client.get(
                self.replacement_key(binding.owner_id, binding.scope_id, binding.request_id)
            ):
                raise execution_failure_error("consultation_cancelled")
            return scope
        except (RedisError, OSError, ValueError) as exc:
            raise ApiError(503, "Guard control unavailable", "guard_storage_unavailable") from exc

    async def fail_normal_execution(self, reservation, execution, *, code):
        """Fence failed work without changing domain, safety, history or Guard verdicts."""
        execution = GuardExecutionV4.model_validate(execution.model_dump(mode="json"))
        if (
            code not in _EXECUTION_FAILURE_ERRORS
            or execution.binding != reservation.request.binding
            or execution.decision not in {"ALLOW", "ALLOW_WITH_CAUTION"}
        ):
            raise ValueError("Invalid normal execution failure")

        def change(scope, record, now):
            record.validate_dispatch_completion(execution)
            if record.phase != "DISPATCHED" or record.dispatch != execution.dispatch:
                raise _conflict()
            record.phase, record.execution_failure = "FAILED", code
            if code == "consultation_cancelled" and execution.decision == "ALLOW":
                record.cancelled_input_fingerprint = execution.input_text_fingerprint
            scope.active_request_id = None
            # No successful turn or new history: retain the existing version and expiry.

        return await self._change(reservation, change, deadline_failure=True)

    async def mark_uncertain(self, reservation):
        def change(scope, record, now):
            record.phase = "UNCERTAIN"

        return await self._change(reservation, change)

    async def complete_terminal(
        self, reservation, receipt, *, safety_mutation=None, safety_batch=None
    ):
        """Save raw-free evidence and safety together; no domain snapshot or answer prose."""
        receipt = parse_guard_receipt(receipt.model_dump(mode="json"))
        support_only = isinstance(receipt, GuardSupportReceiptV6)
        deadline_failure = (
            receipt.contract_version == 5
            and receipt.failure_stage == "DEADLINE"
            or support_only
            and receipt.timed_out_at_ms is not None
        )
        if support_only and (safety_mutation is not None or safety_batch is not None):
            raise ValueError("Pending support cannot write clinical reports")
        if safety_mutation is not None and safety_batch is not None:
            raise ValueError("Ambiguous safety completion")
        if safety_batch is not None:
            safety_batch = GuardSafetyMutationBatch.model_validate(
                safety_batch.model_dump(
                    mode="json",
                )
            )
            safety_batch.validate_receipt(receipt, reservation.request.binding.owner_id)
        if safety_mutation is not None:
            safety_mutation = GuardSafetyMutation.model_validate(
                safety_mutation.model_dump(mode="json"),
            )
        if getattr(receipt, "safety_state_write_failed", False) and not support_only:
            raise ValueError("Cannot complete failed safety qualification")

        def change(scope, record, now):
            if support_only and receipt.bounded_observations:
                if record.dispatch == receipt.dispatch_before:
                    record.dispatch = record.dispatch.complete_observations(
                        receipt.bounded_observations,
                    )
                elif record.dispatch != receipt.dispatch:
                    raise ValueError("Support observation lost its current dispatch source")
            record.validate_dispatch_completion(receipt)
            if support_only:
                scope.safety = receipt.apply(scope.safety, datetime.fromtimestamp(now, UTC))
            if deadline_failure and receipt.timed_out_at_ms > int(time.time() * 1000):
                raise ValueError("Future deadline snapshot is invalid")
            if (
                record.dispatch is not None
                and int(time.time() * 1000) >= record.dispatch.deadline_ms
                and not deadline_failure
            ):
                raise _conflict()
            if not deadline_failure and set(receipt.required_providers) != set(
                record.dispatched_providers
            ):
                raise ValueError("Missing dispatch records")
            if receipt.contract_version == 4:
                if receipt.qualification.binding != record.binding:
                    raise ValueError("Semantic receipt owner or request mismatch")
                if bool(receipt.safety_reports) != (safety_batch is not None):
                    raise ValueError("V4 reports require their complete atomic batch")
            if safety_batch is not None:
                if safety_batch.binding != record.binding:
                    raise ValueError("Session batch binding mismatch")
                scope.safety = safety_batch.apply(scope.safety, datetime.fromtimestamp(now, UTC))
                scope.source_kinds = session_safety_sources(scope.safety)
            if safety_mutation is not None:
                if (
                    safety_mutation.binding != record.binding
                    or receipt.contract_version not in (2, 3)
                    or receipt.decision != "SAFETY_GUIDE"
                    or receipt.safety_report_kind != safety_mutation.report.kind
                    or receipt.basis
                    != {
                        "MEDICAL_SUPPORT": "QUALIFIED_MEDICAL_SUPPORT",
                        "CRISIS_SUPPORT": "QUALIFIED_CRISIS_SUPPORT",
                    }.get(safety_mutation.basis)
                ):
                    raise ValueError("Invalid session safety completion")
                scope.safety = safety_mutation.apply(scope.safety, datetime.fromtimestamp(now, UTC))
                scope.source_kinds = session_safety_sources(scope.safety)
            elif getattr(receipt, "safety_report_kind", None) is not None:
                raise ValueError("Safety receipt requires its atomic state mutation")
            record.receipt = receipt.model_dump(mode="json")
            record.pending_support_on_hold = receipt.decision == "UNAVAILABLE" and bool(
                pending_support(scope.safety)
            )
            record.phase, record.completed_version = "TERMINAL", scope.version + 1
            scope.version += 1
            scope.active_request_id = None
            scope.expires_at = record.expires_at = now + self.ttl_seconds

        return await self._change(reservation, change, deadline_failure=deadline_failure)

    async def complete_normal(
        self,
        reservation,
        domain_repo,
        state,
        expected_version,
        *,
        action,
        expected_safety_fingerprint,
        contract_version,
        safety_mutation=None,
        execution=None,
        history_text=None,
    ):
        """Commit one existing beauty snapshot and its raw-free Guard result in one EXEC."""
        bound = reservation.request.binding
        if (
            domain_repo.client is not self.client
            or state.conversation_id is not None
            or state.owner != bound.owner_id
            or state.last_request_id != bound.request_id
            or state.last_fingerprint != bound.input_fingerprint
            or state.state_version != (expected_version or 0) + 1
            or action not in {"ALLOW", "ALLOW_WITH_CAUTION"}
            or any(key in state.last_response for key in ("guardContext", "guard_context"))
        ):
            raise ValueError("Normal Guard/domain binding mismatch")
        result = SessionGuardNormalResult(
            contract_version=contract_version,
            domain_session_id=state.session_id,
            domain_state_version=state.state_version,
            domain_token_hash=state.token_hash,
            action=action,
            execution=execution,
            response_fingerprint=sha256(
                json.dumps(
                    state.last_response,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode()
            ).hexdigest(),
        )
        if execution is not None and (
            execution.binding != bound
            or execution.safety_report != (safety_mutation.report if safety_mutation else None)
        ):
            raise ValueError("Normal semantic source or safety mutation mismatch")

        history = None
        if (
            action == "ALLOW"
            and execution is not None
            and isinstance(history_text, str)
            and 0 < len(history_text) <= 1000
            and state.memory_epoch is None
            and state.memory_generation is None
            and not (state.native_product_read and state.native_product_read.requires_memory)
        ):
            response = ChatResponse.model_validate(state.last_response)
            if (
                not response.applied_memories
                and response.memory_proposal is None
                and 0 < len(response.answer) <= 2000
                and execution.input_text_fingerprint == sha256(history_text.encode()).hexdigest()
            ):
                history = SessionGuardCachedResponse(
                    binding=bound, user_text=history_text, response=response
                )

        def change(scope, record, now):
            record.validate_dispatch_completion(execution)
            if pending_support(scope.safety):
                raise ValueError("Pending support forbids normal execution")
            if safety_state_fingerprint(scope.safety) != expected_safety_fingerprint:
                raise ValueError("Guard safety source changed before normal completion")
            if set(record.dispatched_providers) != {"decisions", "moderation"}:
                raise ValueError("Normal completion requires both provider dispatch records")
            if safety_mutation is not None:
                mutation = GuardSafetyMutation.model_validate(
                    safety_mutation.model_dump(mode="json"),
                )
                if (
                    mutation.binding != bound
                    or mutation.basis != "PAST_CAUTION"
                    or action != "ALLOW_WITH_CAUTION"
                ):
                    raise ValueError("Invalid normal safety mutation")
                scope.safety = mutation.apply(scope.safety, datetime.fromtimestamp(now, UTC))
                scope.source_kinds = session_safety_sources(scope.safety)
            record.phase, record.normal_result = "NORMAL", result
            scope.response_sources = (
                (*scope.response_sources, bound.request_id)[-4:] if history is not None else ()
            )
            record.completed_version = scope.version + 1
            scope.version += 1
            scope.active_request_id = None
            scope.expires_at = record.expires_at = now + self.ttl_seconds

        return await self._change(
            reservation,
            change,
            domain=(domain_repo, state, expected_version),
            cache=(self.response_key(bound.owner_id, bound.request_id), history.model_dump_json())
            if history is not None
            else None,
            allow_replacement=action == "ALLOW",
        )

    async def complete_response(
        self,
        reservation,
        cache,
        execution,
        *,
        safety_fingerprint,
        safety_mutation=None,
    ):
        cache = SessionGuardCachedResponse.model_validate(cache.model_dump(mode="json"))
        execution = GuardExecutionV4.model_validate(execution.model_dump(mode="json"))
        if safety_mutation is not None:
            safety_mutation = GuardSafetyMutation.model_validate(
                safety_mutation.model_dump(mode="json"),
            )
            if (
                safety_mutation.binding != cache.binding
                or safety_mutation.basis != "PAST_CAUTION"
                or execution.decision != "ALLOW_WITH_CAUTION"
            ):
                raise ValueError("Invalid standalone caution mutation")
        if (
            cache.binding != reservation.request.binding
            or execution.binding != cache.binding
            or execution.input_text_fingerprint != sha256(cache.user_text.encode()).hexdigest()
            or execution.safety_report != (safety_mutation.report if safety_mutation else None)
        ):
            raise ValueError("Standalone response lost its input or safety source")

        def change(scope, record, now):
            record.validate_dispatch_completion(execution)
            if (
                pending_support(scope.safety)
                or safety_state_fingerprint(scope.safety) != safety_fingerprint
            ):
                raise ValueError("Standalone safety control changed")
            if safety_mutation is not None:
                scope.safety = safety_mutation.apply(scope.safety, datetime.fromtimestamp(now, UTC))
                scope.source_kinds = session_safety_sources(scope.safety)
            record.normal_result = SessionGuardStandaloneResult(
                action=execution.decision,
                execution=execution,
                response_fingerprint=self._cache_fingerprint(cache),
            )
            record.phase, record.completed_version = "NORMAL", scope.version + 1
            scope.response_sources = (*scope.response_sources, record.binding.request_id)[-4:]
            scope.active_request_id = None
            scope.version += 1
            scope.expires_at = record.expires_at = now + self.ttl_seconds

        return await self._change(
            reservation,
            change,
            allow_replacement=execution.decision == "ALLOW",
            cache=(
                self.response_key(cache.binding.owner_id, cache.binding.request_id),
                cache.model_dump_json(),
            ),
        )

    async def delete_owner(self, owner: str):
        """Called after the real owner deletion gate blocks writes; never touch another owner."""
        self._available()
        digest = sha256(owner.encode()).hexdigest()
        try:
            for kind, model in (
                ("scope", SessionGuardScope),
                ("request", SessionGuardRequest),
                ("response", SessionGuardCachedResponse),
                ("ar-ack", SessionGuardArAcknowledgement),
                ("ar-reply", SessionGuardArReply),
                ("ar-state", GuardArStateReport),
            ):
                prefix = f"vishue:chat:guard:{kind}:{digest}:"
                async for key in self.client.scan_iter(match=prefix + "*", count=200):
                    if not key.startswith(prefix):
                        raise ValueError("Invalid Guard deletion key")
                    identifier = UUID(key.removeprefix(prefix))
                    for attempt in range(3):
                        try:
                            async with self.client.pipeline(transaction=True) as pipe:
                                await pipe.watch(key)
                                raw = await pipe.get(key)
                                if raw is None:
                                    break
                                data = model.model_validate_json(raw)
                                actual_owner = (
                                    data.owner_id
                                    if kind in {"scope", "ar-state"}
                                    else data.binding.owner_id
                                )
                                actual_id = (
                                    data.session_id
                                    if kind == "scope"
                                    else data.scope_id
                                    if kind == "ar-state"
                                    else data.binding.request_id
                                )
                                if actual_owner != owner or actual_id != identifier:
                                    raise ValueError("Guard deletion owner/key mismatch")
                                pipe.multi()
                                pipe.delete(key)
                                ack = await pipe.execute()
                                if len(ack) != 1 or type(ack[0]) is not int:
                                    raise ValueError("Guard deletion unconfirmed")
                                break
                        except WatchError:
                            if attempt == 2:
                                raise
        except (RedisError, OSError, ValueError, TypeError) as exc:
            raise ApiError(503, "Guard cleanup unconfirmed", "guard_storage_unavailable") from exc
