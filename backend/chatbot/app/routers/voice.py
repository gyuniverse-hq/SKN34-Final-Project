from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import ValidationError

from app.core.auth import AuthUser, ChatPrincipal, chat_principal, require_user
from app.core.errors import ApiError
from app.core.ratelimit import RateLimiter, get_rate_limiter
from app.schemas.voice import ArSpeechRequest, ArTranscriptionContext
from app.services.speech_service import synthesize_ar_reply
from app.services.transcription_service import TranscriptionService
from app.services.voice_session_service import VoiceOffer, create_voice_session

router = APIRouter(prefix="/api/chat", tags=["chat"])
MAX_RECORDING_BYTES = 1024 * 1024


@router.post("/ar-control/speech")
async def speech(
    body: ArSpeechRequest,
    request: Request,
    user: AuthUser = Depends(require_user),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> Response:
    if not await limiter.allow("ar-voice-speech:user:" + user.id):
        raise ApiError(429, "Too many speech requests", "rate_limited")
    audio = await synthesize_ar_reply(body.text, request.headers["authorization"])
    headers = {"Cache-Control": "private, no-store"}
    if audio is None:
        return Response(status_code=204, headers=headers)
    return Response(audio, media_type="audio/wav", headers=headers)


@router.post("/ar-control/voice-session")
async def voice_session(
    body: VoiceOffer,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> dict[str, str]:
    if not await limiter.allow("ar-voice-session:" + principal.rate_limit_key):
        raise ApiError(429, "Too many voice sessions", "rate_limited")
    return {"sdp": await create_voice_session(body)}


@router.post("/ar-control/transcribe")
async def transcribe(
    request: Request,
    principal: ChatPrincipal = Depends(chat_principal),
    limiter: RateLimiter = Depends(get_rate_limiter),
    service: TranscriptionService = Depends(),
    context_header: str | None = Header(
        default=None, alias="X-Vishue-Transcription-Context", max_length=4096
    ),
) -> dict[str, str]:
    if not await limiter.allow("ar-voice:" + principal.rate_limit_key):
        raise ApiError(429, "Too many recordings", "rate_limited")
    try:
        context = (
            ArTranscriptionContext()
            if context_header is None
            else ArTranscriptionContext.model_validate_json(
                unquote(context_header, errors="strict")
            )
        )
    except (ValidationError, UnicodeError) as exc:
        raise ApiError(400, "Invalid transcription context", "stt_invalid_context") from exc
    recording = bytearray()
    async for chunk in request.stream():
        if len(recording) + len(chunk) > MAX_RECORDING_BYTES:
            raise ApiError(413, "Recording is too large", "stt_too_large")
        recording.extend(chunk)
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    return {"text": await service.transcribe(bytes(recording), media_type, context)}
