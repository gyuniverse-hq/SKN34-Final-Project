"""Read-only admin Ops summaries (recommendations, chatbot probe, system)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
from fastapi import Depends
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.models.cart_recommendation import CartRecommendationVisitRow
from app.models.recommendation_feedback import (
    RecommendationImpressionRow,
    SkincareRecommendationEventRow,
)
from app.schemas.admin import (
    ModelUsage,
    OpsChatbot,
    OpsChatbotDependencies,
    OpsChatbotRuntime,
    OpsChatbotTraffic,
    OpsModelUsage,
    OpsProbe,
)


def _optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _version_label(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value):
        return value
    return None


def _langfuse_project_url(value: str | None) -> str | None:
    url = (value or "").strip()
    if re.fullmatch(
        r"https://(?:(?:us|jp)\.cloud|cloud|hipaa)\.langfuse\.com/project/[A-Za-z0-9_-]{1,100}/?",
        url,
    ):
        return url
    return None


class AdminOpsService:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings

    async def recommendations(self) -> dict:
        impressions = await self.session.scalar(
            select(func.count()).select_from(RecommendationImpressionRow)
        )
        skincare_events = await self.session.scalar(
            select(func.count()).select_from(SkincareRecommendationEventRow)
        )
        cart_visits = await self.session.scalar(
            select(func.count()).select_from(CartRecommendationVisitRow)
        )
        return {
            "arPaletteMode": self.settings.ar_palette_mode,
            "arPaletteExperiment": self.settings.ar_palette_experiment or None,
            "cartRecommendationExperiment": self.settings.cart_recommendation_experiment or None,
            "counts": {
                "recommendationImpressions": int(impressions or 0),
                "skincareEvents": int(skincare_events or 0),
                "cartRecommendationVisits": int(cart_visits or 0),
            },
        }

    def _chatbot_base(self) -> str | None:
        base = (self.settings.chatbot_base_url or "").strip().rstrip("/")
        try:
            parsed = httpx.URL(base)
            valid_base = (
                parsed.scheme in {"http", "https"}
                and parsed.host
                and not parsed.userinfo
                and not parsed.query
                and not parsed.fragment
            )
        except httpx.InvalidURL:
            valid_base = False
        return base if valid_base else None

    async def model_usage(self) -> OpsModelUsage:
        base = self._chatbot_base()
        token = self.settings.chatbot_ops_token
        if not base or not token:
            return OpsModelUsage(status="unconfigured")
        try:
            async with httpx.AsyncClient(timeout=7) as client:
                response = await client.get(
                    f"{base}/internal/chat-ops/model-usage",
                    headers={"X-Chatbot-Ops-Token": token.get_secret_value()},
                )
            response.raise_for_status()
            data = response.json()
            if data is None:
                return OpsModelUsage(status="unconfigured")
            return OpsModelUsage(status="ready", usage=ModelUsage.model_validate(data))
        except (httpx.HTTPError, ValueError):
            return OpsModelUsage(status="unavailable")

    async def chatbot(self) -> OpsChatbot:
        project_url = _langfuse_project_url(self.settings.admin_langfuse_project_url)
        base = self._chatbot_base()
        if not base:
            return OpsChatbot(
                configured=False,
                error="CHATBOT_BASE_URL is missing or invalid",
                langfuse_project_url=project_url,
            )
        async with httpx.AsyncClient(timeout=3.0) as client:
            (healthz, _), (readyz, body), traffic = await asyncio.gather(
                self._probe(client, f"{base}/healthz"),
                self._probe(client, f"{base}/readyz"),
                self._traffic(client, base),
            )
        dependencies = None
        runtime = None
        if body is not None:
            dependencies = OpsChatbotDependencies(
                redis=_optional_bool(body.get("redis")),
                catalog=_optional_bool(body.get("catalog")),
                llm_configured=_optional_bool(body.get("llmConfigured")),
            )
            versions = body.get("promptVersions")
            runtime = OpsChatbotRuntime(
                llm_model=_version_label(body.get("llmModel")),
                prompt_versions={
                    key: version
                    for key in ("g1", "knowledge")
                    if isinstance(versions, dict) and (version := _version_label(versions.get(key)))
                },
            )
        return OpsChatbot(
            configured=True,
            base_url=base,
            healthz=healthz,
            readyz=readyz,
            dependencies=dependencies,
            runtime=runtime,
            traffic_status=(
                "ready"
                if traffic
                else "unavailable"
                if self.settings.chatbot_ops_token
                else "unconfigured"
            ),
            traffic=traffic,
            langfuse_project_url=project_url,
        )

    async def system(self) -> dict:
        lip = Path(self.settings.admin_lip_eval_dir)
        version = None
        try:
            version = (
                await self.session.execute(text("select version_num from alembic_version"))
            ).scalar()
        except Exception:
            version = None
        lip_exists = await asyncio.to_thread(lip.is_dir)
        return {
            "env": self.settings.env,
            "adminEnabled": self.settings.admin_enabled,
            "alembicHead": version,
            "lipEvalDir": str(lip),
            "lipEvalDirExists": lip_exists,
            "llmConfigured": bool(
                self.settings.llm_api_key and (self.settings.llm_model or self.settings.astra_model)
            ),
            "chatbotBaseUrl": self.settings.chatbot_base_url,
            "corsOriginCount": len(self.settings.cors_origins),
        }

    async def _probe(self, client: httpx.AsyncClient, url: str) -> tuple[OpsProbe, dict | None]:
        try:
            async with asyncio.timeout(3):
                response = await client.get(url)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            return OpsProbe(ok=False), None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("ok"), bool):
            return OpsProbe(ok=False, status=response.status_code), None
        return OpsProbe(ok=response.is_success and body["ok"], status=response.status_code), body

    async def _traffic(self, client: httpx.AsyncClient, base: str) -> OpsChatbotTraffic | None:
        token = self.settings.chatbot_ops_token
        if not token:
            return None
        try:
            async with asyncio.timeout(2):
                response = await client.get(
                    f"{base}/internal/chat-ops/traffic",
                    headers={"X-Chatbot-Ops-Token": token.get_secret_value()},
                )
            response.raise_for_status()
            return OpsChatbotTraffic.model_validate(response.json())
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
            return None


def get_admin_ops_service(
    session: AsyncSession = Depends(get_session),
) -> AdminOpsService:
    return AdminOpsService(session, get_settings())
