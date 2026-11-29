from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.services.chatbot_health_service import chatbot_readiness

router = APIRouter(tags=["health"], include_in_schema=False)


@router.get("/healthz")
async def healthz() -> dict[str, bool]:
    """Liveness: the process answers. No dependency checks, so a DB outage never restarts pods."""
    return {"ok": True}


@router.get("/readyz")
async def readyz() -> JSONResponse:
    """Check the configured Redis and Catalog API; report LLM configuration without a model call."""
    status = await chatbot_readiness()
    return JSONResponse(status, status_code=200 if status["ok"] else 503)
