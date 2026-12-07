"""Guard first, then preserve the existing consultation path and its atomic completion."""

import asyncio
import json
import time
from functools import partial

from app.core.errors import ApiError, UpstreamError
from app.repositories.owner_deletion_repository import legacy_owner_access
from app.repositories.session_input_guard_repository import (
    SessionInputGuardRepository,
    execution_failure_error,
    is_known_execution_failure,
)
from app.schemas.chat import RecentChatMessage
from app.schemas.input_guard import parse_guard_receipt
from app.schemas.input_guard_session_cache import SessionGuardCachedResponse, SessionGuardStyleState
from app.schemas.session_input_guard import InputGuardMarker
from app.schemas.style_recipe import StyleCandidateRef
from app.services.chat_session_preflight_service import chat_request_identity, read_chat_session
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
from app.services.session_input_guard_service import (
    SessionInputGuardAdapter,
    prepare_normal_guard_commit,
)
from app.services.unified_request_preparation import (
    requires_legacy_context,
    validate_catalog_look_selection,
    validate_catalog_product_selection,
)


async def _verify_catalog_selection(chat, request, parent_deadline, *, same_session_product):
    screen, style = request.screen_context, request.style_context
    if (
        (request.chat_context is not None or requires_legacy_context(request))
        and not same_session_product
        or request.style_search
        or request.style_compare
        or request.ar_context is not None
        or request.guard_safety_only
        or chat._catalog is None
        or chat._unified is None
        or screen
        and (screen.ingredient_comparison is not None or screen.look_id and screen.style_id)
        or style
        and (style.recipe_id or style.recipe_version or style.current_step)
    ):
        return None
    look = (style.kind, style.look_id) if style is not None else None
    if screen and (screen.look_id or screen.style_id):
        screen_look = ("video", screen.style_id) if screen.style_id else ("catalog", screen.look_id)
        if look is not None and look != screen_look:
            return None
        look = screen_look
    if same_session_product and look is not None:
        return None
    if look is None and not (screen and screen.product_id):
        return None
    if look is not None and screen and (screen.product_id or screen.option_id or screen.shade_id):
        return None

    async def read(method, *args):
        return await getattr(chat._catalog, method)(*args)

    try:
        # Leave provider time available when Catalog is slow or unavailable.
        deadline = min(parent_deadline, asyncio.get_running_loop().time() + 1.5)
        async with asyncio.timeout_at(deadline):
            if look is not None:
                await validate_catalog_look_selection(read, *look)
                return "style"
            await validate_catalog_product_selection(
                read, screen.product_id, screen.option_id, screen.shade_id
            )
            return "product"
    except (ApiError, UpstreamError, TimeoutError):
        return None


async def request_guard_replacement(chat, request, owner):
    if chat._input_guard is None or chat._sessions is None:
        raise ApiError(503, "Guard is not configured", "guard_storage_unavailable")
    owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
    async with legacy_owner_access(owner_id):
        repo = SessionInputGuardRepository(chat._sessions.client, chat._sessions.ttl_seconds)
        return await repo.request_replacement(
            owner, request.guard_context, request.request_id, request.replacement_request_id
        )


async def answer_guarded_session(chat, request, owner):
    guard = chat._input_guard
    if (
        request.guard_context is None
        or chat._sessions is None
        or not isinstance(owner, str)
        or not owner.startswith(("user:", "guest:"))
    ):
        raise ApiError(503, "Guard context required", "guard_context_unavailable")
    repo = SessionInputGuardRepository(chat._sessions.client, chat._sessions.ttl_seconds)
    request_id, fingerprint = chat_request_identity(request, owner)
    owner_id = owner.removeprefix("user:") if owner.startswith("user:") else None
    cached_caution = None
    async with legacy_owner_access(owner_id):
        replay = await repo.lookup_completed(owner, request_id, fingerprint, request.guard_context)
        if replay is not None:
            if replay.request.phase == "NORMAL":
                response = await repo.load_normal_response(replay, chat._sessions)
                proof = replay.request.normal_result.execution
                if proof.decision == "ALLOW_WITH_CAUTION":
                    cached_caution = response, proof
                else:
                    return response
            else:
                response = guard_response(
                    parse_guard_receipt(replay.request.receipt),
                    locale=request.locale,
                    pending_hold=replay.request.pending_support_on_hold,
                )
                response.guard_context = replay.reference
                return response
        if (
            replay is None
            and request.ar_source is not None
            and await repo.expired_ar_source_without_request(
                owner,
                request.guard_context,
                request.ar_source,
                request_id,
            )
        ):
            raise ApiError(
                409,
                "Expired AR source was not admitted",
                "ar_source_expired_before_dispatch",
            )
    if cached_caution is not None:
        response, proof = cached_caution
        await revalidate_caution_replay(response, proof.binding, proof.input_text_fingerprint)
        async with legacy_owner_access(owner_id):
            current = await repo.lookup_completed(
                owner,
                request_id,
                fingerprint,
                request.guard_context,
            )
            if (
                current is None
                or current.request.phase != "NORMAL"
                or current.request.normal_result.execution != proof
            ):
                raise GuardControlRejected("Caution replay source changed")
            restored = await repo.load_normal_response(current, chat._sessions)
            if (
                restored._caution_evidence != response._caution_evidence
                or restored.answer != response.answer
                or restored.knowledge != response.knowledge
            ):
                raise GuardControlRejected("Caution replay answer changed")
            try:
                check_caution_replay(restored, proof.binding, proof.input_text_fingerprint)
            except (ValueError, TypeError) as exc:
                raise GuardControlRejected("Caution replay review changed") from exc
            return restored
    parent_deadline = asyncio.get_running_loop().time() + guard.parent_seconds
    caution_capability = partial(chat.supports_guard_caution, request.model_copy(deep=True))
    create_adapter = partial(
        SessionInputGuardAdapter,
        chat._sessions,
        owner,
        request,
        policy_version=guard.engine.policy_version,
        question_version=guard.engine.question_version,
        parent_deadline=parent_deadline,
        guard_repo=repo,
        caution_capability=caution_capability,
    )
    adapter = create_adapter()
    source = await adapter.prepare()
    catalog_selection = None
    if source.execution_context_unverified:
        if source.source_ready:
            catalog_selection = await _verify_catalog_selection(
                chat,
                request,
                parent_deadline,
                same_session_product=source.screen_product_matches_session,
            )
        if catalog_selection is not None:
            if catalog_selection == "product" and source.screen_product_matches_session:
                # Caution uses only the question and reviewed knowledge, not product facts.
                caution_request = request.model_copy(deep=True, update={"screen_context": None})
                caution_capability = partial(chat.supports_guard_caution, caution_request)
            adapter = create_adapter(
                catalog_selection=catalog_selection, caution_capability=caution_capability
            )
            source = await adapter.prepare()
        if source.execution_context_unverified:
            catalog_selection = None
            adapter = create_adapter(inspection_only=True)
            source = await adapter.prepare()
    resolution, error = None, None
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
        (request.guard_safety_only or source.inspection_only)
        and resolution is not None
        and resolution.normal_execution_allowed
    ):
        resolution = without_normal_execution(resolution)
    if resolution is not None and resolution.normal_execution_allowed:
        # Reserve bounded cleanup inside the existing parent limit, not extra model time.
        execution_deadline = parent_deadline - min(
            0.25,
            (guard.parent_seconds - guard.inspection_seconds) / 2,
        )
        try:
            async with asyncio.timeout_at(execution_deadline):
                preflight = await read_chat_session(request, owner, chat._sessions)
                commit = prepare_normal_guard_commit(
                    resolution, adapter.reservation, session_source=preflight
                )
                prepared = request.model_copy(deep=True)
                prepared._verified_replacement_text = source.replacement_text
                prepared.recent_messages = [
                    RecentChatMessage.model_validate(m) for m in json.loads(source.history_json)
                ]
                prepared._server_history = True
                style_state = SessionGuardStyleState.model_validate_json(source.style_state_json)
                if request.style_search:
                    prepared.style_conditions = style_state.conditions
                    if request.previous_style_candidates:
                        prepared.previous_style_candidates = [
                            StyleCandidateRef(kind=c.kind, look_id=c.look_id)
                            for c in style_state.candidates or []
                        ]
                if request.style_context is not None and catalog_selection != "style":
                    prepared.style_context = style_state.context
                if style_state.context is not None:
                    selected = StyleCandidateRef(
                        kind=style_state.context.kind, look_id=style_state.context.look_id
                    )
                    if request.previous_style_selection is not None:
                        prepared.previous_style_selection = selected.model_copy(deep=True)
                    if request.excluded_style is not None:
                        prepared.excluded_style = selected.model_copy(deep=True)
                prepared._input_guard_pending = commit
                prepared._guard_ar_adjustment = source.ar_adjustment
                prepared._input_guard_original = request.model_copy(deep=True)
                if not await adapter.execution_source_available():
                    resolution = without_normal_execution(resolution)
                else:
                    async with legacy_owner_access(owner_id):
                        await repo.validate_normal_reservation(
                            adapter.reservation,
                            expected_safety_fingerprint=commit.safety_fingerprint,
                            allow_replacement=resolution.action == "ALLOW",
                        )
                    proof = normal_execution_proof(resolution)
                    with caution_model_context(proof, request, owner):
                        if proof.decision == "ALLOW_WITH_CAUTION":

                            async def check_active():
                                await adapter.validate_control()
                                async with legacy_owner_access(owner_id):
                                    await repo.validate_normal_reservation(
                                        adapter.reservation,
                                        expected_safety_fingerprint=commit.safety_fingerprint,
                                    )

                            response = await consult_guard_caution(
                                prepared,
                                proof.binding.request_id,
                                execution_deadline,
                                check_active,
                                product_model=chat._llm,
                                catalog=chat._catalog,
                            )
                        else:
                            response = await chat._answer_consultation(prepared, owner)
                    if response.guard_context is not None:
                        # The domain snapshot and Guard record share one EXEC.
                        async with legacy_owner_access(owner_id):
                            completed = await repo.lookup_completed(
                                owner, request_id, fingerprint, response.guard_context
                            )
                            proof = normal_execution_proof(resolution).model_dump(mode="json")
                            if (
                                completed is None
                                or completed.request.phase != "NORMAL"
                                or completed.request.normal_result.execution.model_dump(
                                    mode="json",
                                )
                                != proof
                            ):
                                raise GuardControlRejected(
                                    "Normal response completion is unconfirmed",
                                )
                            return await repo.load_normal_response(completed, chat._sessions)
                    controls = await adapter.validate_control()
                    cache = SessionGuardCachedResponse(
                        binding=controls.binding,
                        user_text=request.message,
                        response=response,
                        caution_evidence=response._caution_evidence,
                        style_state=style_state.after_response(response),
                        ar_source=(
                            request.ar_source
                            if response.ar_result is not None
                            and response.ar_result.action_proposal is not None
                            else None
                        ),
                    )
                    async with legacy_owner_access(owner_id):
                        completed = await repo.complete_response(
                            adapter.reservation,
                            cache,
                            normal_execution_proof(resolution),
                            safety_fingerprint=commit.safety_fingerprint,
                            safety_mutation=resolution.safety_mutation,
                        )
                    response.guard_context = completed.reference
                    response.input_guard = InputGuardMarker(
                        decision=resolution.action,
                        context_eligible=True,
                    )
                    return response
        except (TimeoutError, asyncio.CancelledError, UpstreamError, ApiError) as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            if isinstance(exc, ApiError):
                if not is_known_execution_failure(exc):
                    raise
                code = exc.code
            else:
                code = (
                    "consultation_cancelled"
                    if cancelled
                    else "consultation_timeout"
                    if isinstance(exc, TimeoutError)
                    else "upstream_error"
                )
            try:
                async with asyncio.timeout_at(parent_deadline), legacy_owner_access(owner_id):
                    await repo.fail_normal_execution(
                        adapter.reservation,
                        normal_execution_proof(resolution),
                        code=code,
                    )
            except (ApiError, TimeoutError) as cleanup_error:
                if cancelled:
                    raise exc from cleanup_error
                # A lost EXEC acknowledgement may already have committed a normal response.
                # Keep its identity and never manufacture success or allow another dispatch.
                raise ApiError(
                    503, "Consultation completion unconfirmed", "guard_completion_unconfirmed"
                ) from cleanup_error
            if cancelled:
                raise
            raise execution_failure_error(code) from exc

    if resolution is not None:
        receipt = (
            support_only_receipt(
                resolution,
                timed_out_at_ms=int(time.time() * 1000) if error else None,
            )
            if resolution.safety_mutation_error
            else resolution.receipt
            if resolution.inspection.qualification is not None
            else processing_failure_receipt(resolution)
        )
    response = guard_response(
        receipt,
        locale=request.locale,
        safety_json=resolution.inspection.controls.safety_state_json
        if resolution
        else error.inspection.controls.safety_state_json,
        support_obligations=resolution.support_obligations if resolution else (),
    )
    if resolution is not None and resolution.safety_mutation_error:
        completed = await adapter.complete_support_only(resolution, deadline_error=error)
    elif error is not None:
        completed = await adapter.complete_deadline_failure(error)
    else:
        controls = await adapter.validate_control()
        if (
            controls.binding != receipt.dispatch.binding
            or adapter.dispatch != receipt.dispatch
            or controls.safety_state_json != resolution.inspection.controls.safety_state_json
        ):
            raise GuardControlRejected("Terminal source changed before completion")
        async with asyncio.timeout_at(parent_deadline), legacy_owner_access(owner_id):
            completed = await repo.complete_terminal(
                adapter.reservation,
                receipt,
                safety_mutation=resolution.safety_mutation,
                safety_batch=resolution.safety_batch,
            )
    response.guard_context = completed.reference
    return response
