from fastapi import APIRouter, Depends

from app.core.auth import ChatPrincipal, chat_principal
from app.core.errors import ApiError
from app.core.ratelimit import RateLimiter, get_rate_limiter
from app.schemas.chat import (
    ArAckRequest,
    ArAckResponse,
    ArControlFeedback,
    ChatRequest,
    ChatResponse,
)
from app.schemas.input_guard_ar_source import GuardArRegistration
from app.schemas.session_input_guard import (
    SessionGuardArRef,
    SessionGuardBootstrap,
    SessionGuardRef,
    SessionGuardReplacement,
)
from app.services.ar_control_service import ArControlAgent, get_ar_control_agent
from app.services.chat_observability import trace_chat_request
from app.services.chat_service import ChatService, get_chat_service
from app.services.conversation_service import ConversationService
from app.services.input_guard_ar_source_service import (
    InputGuardArSourceService,
    get_guard_ar_source_service,
)
from app.services.input_guard_gateway_service import InputGuardGateway
from app.services.input_guard_runtime_service import get_input_guard_gateway
from app.services.nonpersistent_input_guard_service import request_guard_replacement
from app.services.owner_deletion_service import OwnerDeletionService
from app.services.session_input_guard_service import (
    SessionGuardBootstrapService,
    get_guard_bootstrap_service,
)

router = APIRouter(prefix="/api", tags=["chat"])


@router.post("/chat/guard-context", response_model=SessionGuardRef)
async def create_guard_context(
    body: SessionGuardBootstrap,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    gateway: InputGuardGateway | None = Depends(get_input_guard_gateway),
    service: SessionGuardBootstrapService = Depends(get_guard_bootstrap_service),
) -> SessionGuardRef:
    if gateway is None:
        raise ApiError(503, "Guard is not configured", "guard_storage_unavailable")
    owner_id = principal.user.id if principal.user else None
    async with OwnerDeletionService.access(owner_id):
        if not await limiter.allow(principal.rate_limit_key):
            raise ApiError(429, "Too many questions. Please wait a moment.", "rate_limited")
    return await service.create(principal.rate_limit_key)


@router.post("/chat/guard-replacement")
async def replace_guard_request(
    body: SessionGuardReplacement,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    service: ChatService = Depends(get_chat_service),
):
    if not await limiter.allow(principal.rate_limit_key + ":guard-replacement"):
        raise ApiError(429, "Too many questions. Please wait a moment.", "rate_limited")
    return {"status": await request_guard_replacement(service, body, principal.rate_limit_key)}


@router.post("/chat/guard-ar-context", response_model=SessionGuardArRef)
async def register_guard_ar_context(
    body: GuardArRegistration,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    gateway: InputGuardGateway | None = Depends(get_input_guard_gateway),
    service: InputGuardArSourceService = Depends(get_guard_ar_source_service),
) -> SessionGuardArRef:
    if gateway is None:
        raise ApiError(503, "Guard is not configured", "guard_storage_unavailable")
    owner_id = principal.user.id if principal.user else None
    async with OwnerDeletionService.access(owner_id):
        if not await limiter.allow(principal.rate_limit_key + ":guard-ar-source"):
            raise ApiError(429, "Too many questions. Please wait a moment.", "rate_limited")
    return await service.register(principal.rate_limit_key, body)


@router.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    service: ChatService = Depends(get_chat_service),
) -> ChatResponse:
    with trace_chat_request() as observation:
        if body.conversation_id is not None and principal.user is None:
            raise ApiError(403, "Sign in required for persistent chat", "persistent_login_required")
        owner_id = principal.user.id if principal.user else None
        async with OwnerDeletionService.access(owner_id):
            if not await limiter.allow(principal.rate_limit_key):
                raise ApiError(429, "Too many questions. Please wait a moment.", "rate_limited")
        if body.conversation_id is not None:
            if body.guard_context is not None:
                raise ApiError(
                    400, "Persistent chat cannot use a session Guard reference", "invalid_request"
                )
            response = await ConversationService(service).answer(
                principal.user.id, principal.rate_limit_key, body
            )
        else:
            response = await service.answer(body, principal.rate_limit_key)
            async with OwnerDeletionService.access(owner_id):
                if observation is not None:
                    observation.product_ids = [product.id for product in response.products]
                return response
        if observation is not None:
            observation.product_ids = [product.id for product in response.products]
        return response


@router.post("/chat/ar-control/reply")
async def control_reply(
    body: ArControlFeedback,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    agent: ArControlAgent = Depends(get_ar_control_agent),
    gateway: InputGuardGateway | None = Depends(get_input_guard_gateway),
) -> dict[str, str]:
    if (gateway is None) != (body.guard_context is None):
        raise ApiError(503, "Guarded AR reply unavailable", "guard_context_unavailable")
    owner_id = principal.user.id if principal.user else None
    async with OwnerDeletionService.access(owner_id):
        if not await limiter.allow("ar-reply:" + principal.rate_limit_key):
            raise ApiError(429, "Too many questions", "rate_limited")
    if gateway is not None:
        return {"answer": await agent.answer_guarded(body, principal.rate_limit_key)}
    answer = await agent.answer(body, principal.rate_limit_key)
    async with OwnerDeletionService.access(owner_id):
        return {"answer": answer}


@router.post("/chat/acks", response_model=ArAckResponse)
async def acknowledge_ar(
    body: ArAckRequest,
    principal: ChatPrincipal = Depends(chat_principal),
    service: ChatService = Depends(get_chat_service),
) -> ArAckResponse:
    owner_id = principal.user.id if principal.user else None
    if body.guard_context is not None:
        await service.acknowledge_ar(principal.rate_limit_key, body)
        return ArAckResponse(received=True)
    async with OwnerDeletionService.access(owner_id):
        await service.acknowledge_ar(principal.rate_limit_key, body)
        return ArAckResponse(received=True)
