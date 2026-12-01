from typing import Annotated

from fastapi import APIRouter, Header

from app.schemas.chat_ops import ChatTraffic, ModelUsage
from app.services.chat_ops_service import chatbot_traffic, model_usage, record_smoke

router = APIRouter(include_in_schema=False)


@router.get("/internal/chat-ops/traffic", response_model=ChatTraffic)
async def traffic(x_chatbot_ops_token: Annotated[str, Header()] = "") -> ChatTraffic:
    return await chatbot_traffic(x_chatbot_ops_token)


@router.get("/internal/chat-ops/model-usage", response_model=ModelUsage | None)
async def usage(x_chatbot_ops_token: Annotated[str, Header()] = "") -> ModelUsage | None:
    return await model_usage(x_chatbot_ops_token)


@router.post("/internal/chat-ops/smoke")
async def smoke(x_chatbot_ops_token: Annotated[str, Header()] = "") -> dict:
    return await record_smoke(x_chatbot_ops_token)
