from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import PlainTextResponse, Response

from app.core.config import Settings, get_settings
from app.schemas.admin import (
    AccountDeletionSummary,
    AdminStatePatch,
    AuditResponse,
    ChatbotSmokeResult,
    EvalCreate,
    EvalList,
    EvalResponse,
    LipEvalProduct,
    LipEvalProductList,
    LipTriadEvalResponse,
    LookCatalogItem,
    LookCatalogPage,
    LookCatalogPatch,
    MembersSummary,
    NaturalnessCriteriaResponse,
    OpsChatbot,
    OpsExperiments,
    OpsExperimentsPatch,
    OpsMlflow,
    OpsMlflowHistory,
    OpsModelUsage,
    OpsRecommendations,
    OpsSystem,
    OrderResponse,
    Page,
    ProductBulkResult,
    ProductBulkVisibility,
    ProductResponse,
    SkincareServingSummary,
    SkinEvaluationHistory,
    StaffListResponse,
    StaffResponse,
    StaffRoleBody,
    Status,
    StatusChange,
)
from app.services.admin_auth_service import admin_user, staff_user
from app.services.admin_look_catalog_service import (
    AdminLookCatalogService,
    get_admin_look_catalog_service,
)
from app.services.admin_ops_service import AdminOpsService, get_admin_ops_service
from app.services.admin_service import AdminService, get_admin_service
from app.services.admin_staff_service import AdminStaffService, get_admin_staff_service
from app.services.lip_eval_panel_service import LipEvalPanelService, get_lip_eval_panel_service
from app.services.lip_triad_eval_service import LipTriadEvalService, get_lip_triad_eval_service
from app.services.naturalness_criteria_service import get_naturalness_criteria
from app.services.skin_evaluation_service import evaluation_history

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/me", response_model=StaffResponse)
async def me(user=Depends(staff_user)):
    return user


@router.get("/staff", response_model=StaffListResponse)
async def staff_list(
    user=Depends(admin_user),
    service: AdminStaffService = Depends(get_admin_staff_service),
):
    return StaffListResponse(items=await service.list_staff())


@router.put("/staff/{user_id}", response_model=StaffResponse)
async def staff_grant(
    user_id: str,
    body: StaffRoleBody,
    user=Depends(admin_user),
    service: AdminStaffService = Depends(get_admin_staff_service),
):
    item = await service.set_role(user_id, body.role, user)
    return StaffResponse(user_id=item.user_id, email=None, role=item.role)


@router.delete("/staff/{user_id}", status_code=204)
async def staff_revoke(
    user_id: str,
    user=Depends(admin_user),
    service: AdminStaffService = Depends(get_admin_staff_service),
):
    await service.set_role(user_id, None, user)
    return Response(status_code=204)


@router.get("/audit-log", response_model=Page[AuditResponse])
async def audit_log(
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(30, ge=1, le=100),
    user=Depends(admin_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.audit_list(cursor, limit)


@router.get("/orders", response_model=Page[OrderResponse])
async def orders(
    status: Status | None = None,
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(30, ge=1, le=100),
    user=Depends(staff_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.orders(status, cursor, limit)


@router.get("/orders/{ident}", response_model=OrderResponse)
async def order(
    ident: str, user=Depends(staff_user), service: AdminService = Depends(get_admin_service)
):
    return await service.order(ident)


@router.post("/orders/{ident}/status", response_model=OrderResponse)
async def status_change(
    ident: str,
    body: StatusChange,
    user=Depends(admin_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.change_status(ident, body, user["userId"])


@router.get("/products", response_model=Page[ProductResponse])
async def products(
    query: str = Query("", max_length=100),
    category: str | None = None,
    visible: bool | None = None,
    cursor: str | None = Query(None, max_length=64),
    limit: int = Query(30, ge=1, le=100),
    user=Depends(staff_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.products(query, category, cursor, limit, visible=visible)


@router.post("/products/bulk-visibility", response_model=ProductBulkResult)
async def products_bulk_visibility(
    body: ProductBulkVisibility,
    user=Depends(admin_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.bulk_visibility(body.product_ids, body.is_visible, user["userId"])


@router.get("/products/{ident}", response_model=ProductResponse)
async def product(
    ident: str, user=Depends(staff_user), service: AdminService = Depends(get_admin_service)
):
    return await service.product(ident)


@router.patch("/products/{ident}/admin-state", response_model=ProductResponse)
async def patch_product(
    ident: str,
    body: AdminStatePatch,
    user=Depends(admin_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.patch_product(ident, body, user["userId"])


@router.post("/eval-runs", response_model=EvalResponse)
async def create_eval(
    body: EvalCreate, user=Depends(admin_user), service: AdminService = Depends(get_admin_service)
):
    return await service.create_eval(body, user["userId"])


@router.get("/eval-runs", response_model=EvalList)
async def eval_runs(
    kind: str | None = None,
    limit: int = Query(30, ge=1, le=100),
    user=Depends(staff_user),
    service: AdminService = Depends(get_admin_service),
):
    return await service.eval_runs(kind, limit)


@router.get("/eval-runs/{ident}", response_model=EvalResponse)
async def eval_run(
    ident: UUID, user=Depends(staff_user), service: AdminService = Depends(get_admin_service)
):
    return await service.eval_run(ident)


@router.post("/lip-triad-eval", response_model=LipTriadEvalResponse)
async def lip_triad_eval(
    bare: UploadFile = File(..., description="화장 전(맨입술)"),
    real: UploadFile = File(..., description="실제로 바른 입술"),
    ar: UploadFile = File(..., description="AR 적용"),
    user=Depends(admin_user),
    service: LipTriadEvalService = Depends(get_lip_triad_eval_service),
):
    """Score technical metrics and Astra naturalness. Image bytes are discarded after scoring."""
    return await service.evaluate(bare, real, ar, user["userId"])


@router.get("/lip-eval/naturalness-criteria", response_model=NaturalnessCriteriaResponse)
async def lip_eval_naturalness_criteria(user=Depends(staff_user)):
    """Return the current naturalness Likert anchors (same version as Astra scoring)."""
    return get_naturalness_criteria()


@router.get("/lip-eval/products", response_model=LipEvalProductList)
async def lip_eval_products(
    user=Depends(staff_user),
    service: LipEvalPanelService = Depends(get_lip_eval_panel_service),
):
    return await service.list_products()


@router.get("/lip-eval/products/{product_id}", response_model=LipEvalProduct)
async def lip_eval_product(
    product_id: str,
    user=Depends(staff_user),
    service: LipEvalPanelService = Depends(get_lip_eval_panel_service),
):
    return await service.get_product(product_id)


@router.post(
    "/lip-eval/products/{product_id}/raters/{rater_id}/refs", response_model=LipEvalProduct
)
async def lip_eval_save_refs(
    product_id: str,
    rater_id: int,
    bare: UploadFile = File(..., description="화장 전(맨입술)"),
    real: UploadFile = File(..., description="실제로 바른 입술"),
    user=Depends(admin_user),
    service: LipEvalPanelService = Depends(get_lip_eval_panel_service),
):
    """Save bare/real for a rater slot (eval-period retention)."""
    return await service.save_refs(product_id, rater_id, bare, real, user["userId"])


@router.post("/lip-eval/products/{product_id}/raters/{rater_id}/ar", response_model=LipEvalProduct)
async def lip_eval_score_ar(
    product_id: str,
    rater_id: int,
    ar: UploadFile = File(..., description="AR 적용"),
    user=Depends(admin_user),
    service: LipEvalPanelService = Depends(get_lip_eval_panel_service),
):
    """Score AR against stored bare/real for this product × rater slot."""
    return await service.score_ar(product_id, rater_id, ar, user["userId"])


@router.get("/lip-eval/products/{product_id}/raters/{rater_id}/images/{kind}")
async def lip_eval_image(
    product_id: str,
    rater_id: int,
    kind: str,
    user=Depends(staff_user),
    service: LipEvalPanelService = Depends(get_lip_eval_panel_service),
):
    data, mime = await service.read_image(product_id, rater_id, kind)
    return Response(content=data, media_type=mime)


@router.get("/ops/recommendations", response_model=OpsRecommendations)
async def ops_recommendations(
    from_at: str | None = Query(None, alias="from"),
    to_at: str | None = Query(None, alias="to"),
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.recommendations(from_at, to_at)


@router.get("/ops/recommendations.csv")
async def ops_recommendations_csv(
    from_at: str | None = Query(None, alias="from"),
    to_at: str | None = Query(None, alias="to"),
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    body = await service.recommendations_csv(from_at, to_at)
    return PlainTextResponse(body, media_type="text/csv; charset=utf-8")


@router.get("/ops/experiments", response_model=OpsExperiments)
async def ops_experiments(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.experiments()


@router.get("/ops/mlflow", response_model=OpsMlflow)
async def ops_mlflow(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.mlflow()


@router.get("/ops/skin-evaluations", response_model=SkinEvaluationHistory)
async def ops_skin_evaluations(
    user=Depends(staff_user),
    settings: Settings = Depends(get_settings),
):
    return await evaluation_history(settings.admin_mlflow_internal_url)


@router.get("/ops/mlflow/history", response_model=OpsMlflowHistory)
async def ops_mlflow_history(
    stage: Literal["train", "experiment"] = "train",
    page_token: str | None = Query(None, alias="pageToken", max_length=2048),
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.mlflow_history(stage, page_token)


@router.put("/ops/experiments", response_model=OpsExperiments)
async def ops_experiments_put(
    body: OpsExperimentsPatch,
    user=Depends(admin_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.save_experiments(body, user["userId"])


@router.get("/ops/skincare-serving", response_model=SkincareServingSummary)
async def ops_skincare_serving(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.skincare_serving()


@router.get("/ops/members-summary", response_model=MembersSummary)
async def ops_members_summary(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.members_summary()


@router.get("/ops/account-deletions", response_model=AccountDeletionSummary)
async def ops_account_deletions(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.account_deletion_summary()


@router.get("/look-catalog", response_model=LookCatalogPage)
async def look_catalog(
    published: bool | None = None,
    look_type: str | None = Query(None, alias="lookType"),
    cursor: str | None = Query(None, max_length=64),
    limit: int = Query(30, ge=1, le=100),
    user=Depends(staff_user),
    service: AdminLookCatalogService = Depends(get_admin_look_catalog_service),
):
    return await service.list_looks(
        published=published, look_type=look_type, cursor=cursor, limit=limit
    )


@router.patch("/look-catalog/{look_id}", response_model=LookCatalogItem)
async def look_catalog_patch(
    look_id: str,
    body: LookCatalogPatch,
    user=Depends(admin_user),
    service: AdminLookCatalogService = Depends(get_admin_look_catalog_service),
):
    return await service.patch(look_id, body, user["userId"])


@router.get("/ops/chatbot", response_model=OpsChatbot)
async def ops_chatbot(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.chatbot()


@router.get("/ops/chatbot/model-usage", response_model=OpsModelUsage)
async def chatbot_model_usage(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.model_usage()


@router.post("/ops/chatbot/smoke", response_model=ChatbotSmokeResult)
async def chatbot_smoke(
    user=Depends(admin_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.chatbot_smoke()


@router.get("/ops/system", response_model=OpsSystem)
async def ops_system(
    user=Depends(staff_user),
    service: AdminOpsService = Depends(get_admin_ops_service),
):
    return await service.system()
