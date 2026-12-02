"""Admin Ops summaries and console actions (recommendations, chatbot, system, experiments)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import Depends
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.mlflow_client import ar_run_history, latest_ar_runs
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.core.errors import ApiError
from app.core.observability import request_id_var
from app.models.account_deletion import AccountDeletionJobRow
from app.models.cart_recommendation import CartRecommendationVisitRow
from app.models.member import MemberRow
from app.models.recommendation_feedback import (
    RecommendationImpressionRow,
    SkincareRecommendationEventRow,
)
from app.models.reward import RewardAttendanceRow, RewardCouponRow
from app.models.skincare import SkincareServingRow
from app.repositories.admin_repository import AdminRepository
from app.schemas.admin import (
    AccountDeletionSummary,
    ChatbotSmokeResult,
    MembersSummary,
    ModelUsage,
    OpsChatbot,
    OpsChatbotDependencies,
    OpsChatbotRuntime,
    OpsChatbotTraffic,
    OpsExperiments,
    OpsExperimentsPatch,
    OpsMlflow,
    OpsMlflowAb,
    OpsMlflowHistory,
    OpsMlflowRun,
    OpsMlflowTraining,
    OpsModelUsage,
    OpsProbe,
    SkincareServingSummary,
)
from app.services.ar_palette_tracking_service import DEFAULT_EXPERIMENT
from app.services.member_service import TERMS_VERSION
from app.services.runtime_experiments import EXPERIMENTS_KEY, load_effective, merge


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


def _mlflow_url(value: str | None) -> str | None:
    url = (value or "").strip().rstrip("/")
    if re.fullmatch(r"https?://[A-Za-z0-9._:~%/?#\[\]@!$&'()*+,;=-]{1,300}", url):
        return url
    return None


def _mlflow_values(run: dict, group: str) -> dict:
    return {entry["key"]: entry["value"] for entry in run["data"].get(group, [])}


def _mlflow_training(run: dict | None) -> OpsMlflowTraining | None:
    if run is None:
        return None
    tags = _mlflow_values(run, "tags")
    metrics = _mlflow_values(run, "metrics")
    params = _mlflow_values(run, "params")
    return OpsMlflowTraining(
        started_at_ms=run["info"]["start_time"],
        status=_version_label(tags.get("ar.status")),
        skip_reason=_version_label(tags.get("ar.skip_reason")),
        offline_result=_version_label(tags.get("ar.offline_result")),
        baseline_ndcg_at_3=metrics.get("baseline_ndcg_at_3"),
        candidate_ndcg_at_3=metrics.get("candidate_ndcg_at_3"),
        baseline_hit_at_1=metrics.get("baseline_hit_at_1"),
        candidate_hit_at_1=metrics.get("candidate_hit_at_1"),
        dataset_sha256=_version_label(params.get("dataset_sha256")),
        model_sha256=_version_label(params.get("model_sha256")),
        baseline=_version_label(params.get("baseline")),
        data_as_of=params.get("data_as_of"),
        rows=metrics.get("rows"),
        development_rows=metrics.get("development.rows"),
        validation_rows=metrics.get("validation.rows"),
        evaluation_rows=metrics.get("evaluation.rows"),
    )


def _mlflow_ab(run: dict | None) -> OpsMlflowAb | None:
    if run is None:
        return None
    tags = _mlflow_values(run, "tags")
    metrics = _mlflow_values(run, "metrics")
    params = _mlflow_values(run, "params")
    return OpsMlflowAb(
        started_at_ms=run["info"]["start_time"],
        experiment_id=_version_label(tags.get("ar.experiment")),
        result=_version_label(tags.get("ar.ab_result")),
        a_sessions=metrics.get("A.sessions"),
        b_sessions=metrics.get("B.sessions"),
        a_purchase_rate=metrics.get("A.session_to_purchase_rate"),
        b_purchase_rate=metrics.get("B.session_to_purchase_rate"),
        purchase_lift=metrics.get("session_to_purchase_lift"),
        start=params.get("start"),
        end=params.get("end"),
        a_purchases=metrics.get("A.purchase_sessions"),
        b_purchases=metrics.get("B.purchase_sessions"),
        purchase_lift_ci_low=metrics.get("session_to_purchase_lift_ci95.low"),
        purchase_lift_ci_high=metrics.get("session_to_purchase_lift_ci95.high"),
    )


def _parse_bound(value: str | None, *, end: bool) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(400, "Invalid datetime", "invalid_datetime") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    if end and stamp.hour == 0 and stamp.minute == 0 and stamp.second == 0 and "T" not in value:
        stamp = stamp.replace(hour=23, minute=59, second=59)
    return stamp


class AdminOpsService:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings
        self.repo = AdminRepository(session)

    async def recommendations(self, from_at: str | None = None, to_at: str | None = None) -> dict:
        start = _parse_bound(from_at, end=False)
        end = _parse_bound(to_at, end=True)
        if start and end and start > end:
            raise ApiError(400, "from must be before to", "invalid_range")
        effective = await load_effective(self.session, self.settings)

        async def count(model, column):
            stmt = select(func.count()).select_from(model)
            if start is not None:
                stmt = stmt.where(column >= start)
            if end is not None:
                stmt = stmt.where(column <= end)
            return int(await self.session.scalar(stmt) or 0)

        return {
            "arPaletteMode": effective.ar_palette_mode,
            "arPaletteExperiment": effective.ar_palette_experiment or None,
            "cartRecommendationExperiment": effective.cart_recommendation_experiment or None,
            "fromAt": start,
            "toAt": end,
            "counts": {
                "recommendationImpressions": await count(
                    RecommendationImpressionRow, RecommendationImpressionRow.occurred_at
                ),
                "skincareEvents": await count(
                    SkincareRecommendationEventRow, SkincareRecommendationEventRow.occurred_at
                ),
                "cartRecommendationVisits": await count(
                    CartRecommendationVisitRow, CartRecommendationVisitRow.created_at
                ),
            },
        }

    async def recommendations_csv(
        self, from_at: str | None = None, to_at: str | None = None
    ) -> str:
        data = await self.recommendations(from_at, to_at)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["metric", "count", "fromAt", "toAt"])
        counts = data["counts"]
        fr, to = from_at or "", to_at or ""
        writer.writerow(["recommendationImpressions", counts["recommendationImpressions"], fr, to])
        writer.writerow(["skincareEvents", counts["skincareEvents"], fr, to])
        writer.writerow(["cartRecommendationVisits", counts["cartRecommendationVisits"], fr, to])
        return buf.getvalue()

    async def experiments(self) -> OpsExperiments:
        effective = await load_effective(self.session, self.settings)
        return OpsExperiments(
            ar_palette_mode=effective.ar_palette_mode,
            ar_palette_experiment=effective.ar_palette_experiment,
            cart_recommendation_experiment=effective.cart_recommendation_experiment,
            source=effective.source,
            updated_at=effective.updated_at,
        )

    async def mlflow(self) -> OpsMlflow:
        uri = self.settings.admin_mlflow_internal_url
        if not uri:
            return OpsMlflow(status="unconfigured")
        try:
            training, synthetic, ab = await latest_ar_runs(uri, DEFAULT_EXPERIMENT)
            training_summary = _mlflow_training(training)
            synthetic_summary = _mlflow_training(synthetic)
            ab_summary = _mlflow_ab(ab)
        except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError, AttributeError):
            return OpsMlflow(status="unavailable")
        return OpsMlflow(
            status="ready",
            training=training_summary,
            synthetic_training=synthetic_summary,
            ab=ab_summary,
        )

    async def mlflow_history(self, stage: str, page_token: str | None) -> OpsMlflowHistory:
        uri = self.settings.admin_mlflow_internal_url
        if not uri:
            return OpsMlflowHistory(status="unconfigured")
        try:
            records, next_page_token = await ar_run_history(
                uri, DEFAULT_EXPERIMENT, stage, page_token
            )
            runs = []
            for record in records:
                source = _mlflow_values(record, "tags").get("ar.data_source")
                run_id = _version_label(record["info"].get("run_id"))
                if source not in ("db", "synthetic") or not run_id:
                    continue
                runs.append(
                    OpsMlflowRun(
                        run_id=run_id,
                        source=source,
                        training=_mlflow_training(record) if stage == "train" else None,
                        ab=_mlflow_ab(record) if stage == "experiment" else None,
                    )
                )
            return OpsMlflowHistory(status="ready", runs=runs, next_page_token=next_page_token)
        except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError, AttributeError):
            return OpsMlflowHistory(status="unavailable")

    async def save_experiments(self, body: OpsExperimentsPatch, actor_id: str) -> OpsExperiments:
        payload = {
            "arPaletteMode": body.ar_palette_mode,
            "arPaletteExperiment": body.ar_palette_experiment,
            "cartRecommendationExperiment": body.cart_recommendation_experiment,
        }
        before = (await self.experiments()).model_dump(by_alias=True)
        async with self.repo.transaction():
            await self.repo.upsert_runtime_setting(EXPERIMENTS_KEY, payload, actor_id)
            self.repo.audit(
                actor_id,
                "experiments_update",
                "runtime_settings",
                EXPERIMENTS_KEY,
                before,
                payload,
                request_id_var.get() or "admin-console",
            )
        return await self.experiments()

    async def skincare_serving(self) -> SkincareServingSummary:
        row = await self.session.get(SkincareServingRow, 1)
        if row is None:
            return SkincareServingSummary(configured=False)
        payload = row.payload if isinstance(row.payload, dict) else {}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return SkincareServingSummary(
            configured=True,
            data_version=row.data_version,
            updated_hint=row.data_version,
            payload_keys=sorted(str(k) for k in payload)[:40],
            payload_bytes=len(raw),
        )

    async def members_summary(self) -> MembersSummary:
        now = datetime.now(UTC)
        members_total = int(
            await self.session.scalar(select(func.count()).select_from(MemberRow)) or 0
        )
        terms_current = int(
            await self.session.scalar(
                select(func.count())
                .select_from(MemberRow)
                .where(MemberRow.terms_version == TERMS_VERSION)
            )
            or 0
        )
        attendance = int(
            await self.session.scalar(select(func.count()).select_from(RewardAttendanceRow)) or 0
        )
        coupons = int(
            await self.session.scalar(select(func.count()).select_from(RewardCouponRow)) or 0
        )
        trial = int(
            await self.session.scalar(
                select(func.count())
                .select_from(MemberRow)
                .where(MemberRow.skin_trial_run.is_not(None))
            )
            or 0
        )
        subscribed = int(
            await self.session.scalar(
                select(func.count())
                .select_from(MemberRow)
                .where(MemberRow.skin_subscription_until.is_not(None))
                .where(MemberRow.skin_subscription_until > now)
            )
            or 0
        )
        return MembersSummary(
            members_total=members_total,
            terms_version=TERMS_VERSION,
            terms_current=terms_current,
            terms_outdated=max(0, members_total - terms_current),
            attendance_stamps=attendance,
            reward_coupons=coupons,
            skin_trial_run=trial,
            skin_subscription_active=subscribed,
        )

    async def account_deletion_summary(self) -> AccountDeletionSummary:
        counts = {status: 0 for status in ("PENDING", "IN_PROGRESS", "RETRY_REQUIRED", "DONE")}
        rows = await self.session.execute(
            select(AccountDeletionJobRow.status, func.count()).group_by(
                AccountDeletionJobRow.status
            )
        )
        for status, count in rows:
            if status in counts:
                counts[status] = int(count)
        errors = list(
            await self.session.scalars(
                select(AccountDeletionJobRow.error_code)
                .where(AccountDeletionJobRow.error_code.is_not(None))
                .order_by(AccountDeletionJobRow.updated_at.desc())
                .limit(5)
            )
        )
        return AccountDeletionSummary(
            pending=counts["PENDING"],
            in_progress=counts["IN_PROGRESS"],
            retry_required=counts["RETRY_REQUIRED"],
            done=counts["DONE"],
            recent_errors=[code for code in errors if code][:5],
        )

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

    async def chatbot_smoke(self) -> ChatbotSmokeResult:
        base = self._chatbot_base()
        token = self.settings.chatbot_ops_token
        if not base or not token:
            return ChatbotSmokeResult(
                ok=False,
                detail="CHATBOT_BASE_URL과 CHATBOT_OPS_TOKEN이 필요합니다.",
            )
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(
                    f"{base}/internal/chat-ops/smoke",
                    headers={"X-Chatbot-Ops-Token": token.get_secret_value()},
                )
            latency = round((time.perf_counter() - started) * 1000)
            if response.is_success:
                return ChatbotSmokeResult(ok=True, status=response.status_code, latency_ms=latency)
            return ChatbotSmokeResult(
                ok=False,
                status=response.status_code,
                latency_ms=latency,
                detail="스모크 엔드포인트가 실패했습니다.",
            )
        except httpx.HTTPError:
            return ChatbotSmokeResult(
                ok=False,
                detail="챗봇에 연결하지 못했습니다. CHATBOT_BASE_URL을 확인하세요.",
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
        mlflow = _mlflow_url(self.settings.admin_mlflow_url)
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
            "mlflowUrl": mlflow,
            "mlflowHint": None
            if mlflow
            else (
                "클러스터 내부 전용입니다. 로컬에서 "
                "kubectl -n vishue port-forward svc/vishue-mlflow 5000:5000 "
                "후 http://127.0.0.1:5000 을 여세요. "
                "ADMIN_MLFLOW_URL로 링크를 노출할 수 있습니다."
            ),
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


# Silence unused import when merge is only used in tests via runtime_experiments.
_ = merge
