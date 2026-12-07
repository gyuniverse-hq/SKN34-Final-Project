import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

Role = Literal["admin", "viewer"]
Status = Literal["pending", "paid", "preparing", "shipped", "delivered", "canceled"]
Label = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9가-힣 _()−+-]{1,64}$")]
Version = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
Number = Annotated[float, Field(allow_inf_nan=False, strict=True)]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", alias_generator=to_camel, populate_by_name=True, allow_inf_nan=False
    )


class StatusChange(Contract):
    status: Status
    reason: str = Field(default="", max_length=200)


class AdminStatePatch(Contract):
    is_visible: bool | None = None
    stock: int | None = Field(default=None, ge=0, le=2_000_000_000, strict=True)

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set or (
            "is_visible" in self.model_fields_set and self.is_visible is None
        ):
            raise ValueError("empty patch or null visibility")
        return self


class Estimate(Contract):
    estimate: Number | None = None
    low: Number | None = None
    high: Number | None = None
    n: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def interval(self):
        if self.estimate is not None and self.n < 1:
            raise ValueError("measured estimates need a sample")
        if (self.low is None) != (self.high is None):
            raise ValueError("both confidence bounds are required")
        if self.low is not None and (
            self.estimate is None or not self.low <= self.estimate <= self.high
        ):
            raise ValueError("invalid confidence interval")
        return self


class Factors(Contract):
    total: Estimate
    texture: Estimate
    shading: Estimate
    gloss: Estimate
    boundary: Estimate
    adhesion: Estimate

    @model_validator(mode="after")
    def score_ranges(self):
        for field in ("total", "texture", "shading", "gloss", "boundary", "adhesion"):
            value = getattr(self, field)
            maximum = 5 if field == "total" else 1
            if any(
                number is not None and not 0 <= number <= maximum
                for number in (value.estimate, value.low, value.high)
            ):
                raise ValueError("score is outside the rubric range")
        return self


class Reliability(Contract):
    rater_count: int = Field(ge=0, strict=True)
    icc21: Number | None = Field(default=None, le=1)
    icc2k: Number | None = Field(default=None, le=1)
    normalized_icc: Number | None = Field(default=None, le=1)
    alpha: Number | None = Field(default=None, le=1)


class GroupEstimate(Contract):
    label: Literal[
        "glossy",
        "satin",
        "matte",
        "velvet",
        "sheer",
        "cream",
        "shimmer",
        "open",
        "closed",
        "q1",
        "q2",
        "q3",
        "q4",
        "unknown",
    ]
    total: Estimate


class Correlation(Contract):
    metric: Literal[
        "edge_width", "flat_ratio", "hf_corr_bare", "hf_std", "highlight_area", "lum_spread"
    ]
    spearman: Number | None = Field(default=None, ge=-1, le=1)


class CodeMetric(Contract):
    metric: Version
    value: Estimate


class PairedComparison(Contract):
    previous_renderer_commit: str = Field(pattern=r"^[0-9a-f]{7,40}$")
    method: Literal["face-paired-bootstrap"]
    total_delta: Estimate


class EvalSummary(Contract):
    factors: Factors
    reliability: Reliability
    mdc95: Number | None = Field(default=None, ge=0)
    finishes: list[GroupEstimate] = Field(default_factory=list, max_length=20)
    mouths: list[GroupEstimate] = Field(default_factory=list, max_length=10)
    ita_bins: list[GroupEstimate] = Field(default_factory=list, max_length=20)
    correlations: list[Correlation] = Field(default_factory=list, max_length=30)
    code_metrics: list[CodeMetric] = Field(default_factory=list, max_length=30)
    paired_comparison: PairedComparison | None = None
    vlm_verdict: Literal["대체 가능", "보조만", "쓰지 않음", "판정 불가"] = "판정 불가"
    unmeasured: list[Literal["색 재현", "피팅 안정성", "VLM 판정", "짝 비교", "사람 평가"]] = Field(
        default_factory=list, max_length=5
    )


class EvalCreate(Contract):
    kind: Literal["human", "bench", "judge"]
    renderer_commit: str = Field(pattern=r"^[0-9a-f]{7,40}$")
    renderer_dirty: bool
    rubric_version: Version
    metric_version: Version
    # Hash of the benchmark manifest, never an individual image hash.
    benchmark_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary_json: EvalSummary

    @model_validator(mode="before")
    @classmethod
    def reject_sensitive_strings(cls, data):
        def walk(value, key=""):
            if isinstance(value, dict):
                for name, child in value.items():
                    walk(child, name)
            elif isinstance(value, list):
                for child in value:
                    walk(child, key)
            elif isinstance(value, str) and (
                len(value.encode("utf8")) > 1024
                or re.search(
                    r"https?:|www\.|[/\\]|\.(?:png|jpg|jpeg|webp)|image[_ -]?id", value, re.I
                )
            ):
                raise ValueError("paths, URLs and image references are forbidden")

        walk(data)
        return data


class StaffResponse(Contract):
    user_id: str
    email: str | None
    role: Role


class StaffListItem(Contract):
    user_id: str
    role: Role
    created_at: datetime


class StaffRoleBody(Contract):
    role: Role


class StaffListResponse(Contract):
    items: list[StaffListItem]


class OrderLineResponse(Contract):
    id: int
    product_id: str
    product_name: str
    shade_id: str | None
    quantity: int
    unit_price_krw: int = Field(alias="unitPriceKRW")


class OrderResponse(Contract):
    id: str
    user_id: str
    amount_krw: int = Field(alias="amountKRW")
    order_name: str
    status: Status
    created_at: datetime | None
    paid_at: datetime | None
    payment_key: str | None
    next_statuses: list[Status]
    lines: list[OrderLineResponse] | None = None


class ShadeResponse(Contract):
    id: str
    name: str
    hex: str
    measure_method: str | None
    color_source: str | None
    color_confidence: float | None


class ProductResponse(Contract):
    id: str
    name: str
    brand: str
    category: str
    price_krw: int = Field(alias="priceKRW")
    is_visible: bool
    stock: int | None
    shade_count: int
    measurement_methods: list[str]
    shades: list[ShadeResponse] | None = None


class AuditResponse(Contract):
    id: str
    actor_user_id: str | None
    action: str
    target_type: str
    target_id: str
    before_json: dict[str, Any] | None
    after_json: dict[str, Any] | None
    request_id: str
    created_at: datetime


class EvalResponse(EvalCreate):
    id: str
    created_at: datetime


class Page[T](Contract):
    items: list[T]
    next_cursor: str | None = None


class EvalList(Contract):
    items: list[EvalResponse]


class TechnicalMetricItem(Contract):
    value: Number | None = None
    bare_value: Number | None = None
    beats_bare: bool | None = None
    pass_line: Number | None = None
    verdict: Literal["pass", "fail", "report_only"]
    method: str | None = None


class TechnicalTrack(Contract):
    criteria_version: Version
    overall: Literal["pass", "fail", "report_only"]
    items: dict[str, TechnicalMetricItem]


class NaturalnessTrack(Contract):
    criteria_version: Version
    scores: dict[str, int]
    mean: Number
    brief_reason: str = ""
    model: str | None = None


class LipTriadEvalResponse(Contract):
    id: str
    technical: TechnicalTrack
    naturalness: NaturalnessTrack
    retained_images: bool = False


class NaturalnessCriteriaScale(Contract):
    min: int = Field(ge=1, le=5, strict=True)
    max: int = Field(ge=1, le=5, strict=True)
    note: str = ""


class NaturalnessCriteriaItem(Contract):
    id: str
    label: str
    text: str
    likert: dict[str, str]


class NaturalnessCriteriaResponse(Contract):
    version: Version
    title: str
    scale: NaturalnessCriteriaScale
    items: list[NaturalnessCriteriaItem]


class LipEvalRater(Contract):
    id: int
    label: str


class LipEvalImageUrls(Contract):
    bare: str | None = None
    real: str | None = None
    ar: str | None = None


class LipEvalSlot(Contract):
    rater_id: int
    label: str
    has_bare: bool
    has_real: bool
    has_ar: bool
    ready_for_ar: bool
    scored: bool
    technical: dict | None = None
    naturalness: dict | None = None
    scored_at: str | None = None
    image_urls: LipEvalImageUrls


class LipEvalAggregate(Contract):
    scored_count: int
    finalized: bool
    naturalness_mean: Number | None = None
    technical_overall_pass_rate: Number | None = None
    metric_means: dict[str, Number] | None = None


class LipEvalProduct(Contract):
    id: str
    brand: str
    name: str
    shade: str
    sort_order: int
    aggregate: LipEvalAggregate
    slots: list[LipEvalSlot]
    raters: list[LipEvalRater] | None = None
    last_score: dict | None = None


class LipEvalProductList(Contract):
    items: list[LipEvalProduct]
    raters: list[LipEvalRater]


class OpsRecommendationCounts(Contract):
    recommendation_impressions: int
    skincare_events: int
    cart_recommendation_visits: int


class OpsRecommendations(Contract):
    ar_palette_mode: str
    ar_palette_experiment: str | None = None
    cart_recommendation_experiment: str | None = None
    counts: OpsRecommendationCounts
    from_at: datetime | None = None
    to_at: datetime | None = None


class OpsExperiments(Contract):
    ar_palette_mode: Literal["legacy", "collect", "model", "experiment"]
    ar_palette_experiment: str = Field(default="", pattern=r"^([a-z0-9-]{1,16})?$")
    cart_recommendation_experiment: str = Field(default="", pattern=r"^([a-z0-9-]{1,16})?$")
    source: Literal["env", "override"] = "env"
    updated_at: datetime | None = None


class OpsExperimentsPatch(Contract):
    ar_palette_mode: Literal["legacy", "collect", "model", "experiment"]
    ar_palette_experiment: str = Field(default="", pattern=r"^([a-z0-9-]{1,16})?$")
    cart_recommendation_experiment: str = Field(default="", pattern=r"^([a-z0-9-]{1,16})?$")


class LookCatalogItem(Contract):
    look_id: str
    youtube_id: str
    video_title: str | None = None
    look_type: str | None = None
    style_group: str | None = None
    style_tag: str | None = None
    catalog_title: str | None = None
    catalog_position: int | None = None
    catalog_link_status: str | None = None
    is_catalog_published: bool


class LookCatalogPage(Contract):
    items: list[LookCatalogItem]
    next_cursor: str | None = None


class LookCatalogPatch(Contract):
    is_catalog_published: bool | None = None
    catalog_position: int | None = Field(default=None, ge=0, le=1_000_000, strict=True)

    @model_validator(mode="after")
    def require_field(self):
        if self.is_catalog_published is None and self.catalog_position is None:
            raise ValueError("empty patch")
        return self


class SkincareServingSummary(Contract):
    configured: bool
    data_version: str | None = None
    updated_hint: str | None = None
    payload_keys: list[str] = Field(default_factory=list)
    payload_bytes: int | None = None


class MembersSummary(Contract):
    members_total: int
    terms_version: str
    terms_current: int
    terms_outdated: int
    attendance_stamps: int
    reward_coupons: int
    skin_trial_run: int
    skin_subscription_active: int


class AccountDeletionSummary(Contract):
    pending: int
    in_progress: int
    retry_required: int
    done: int
    recent_errors: list[str] = Field(default_factory=list)


class ProductBulkVisibility(Contract):
    product_ids: list[str] = Field(min_length=1, max_length=100)
    is_visible: bool


class ProductBulkResult(Contract):
    updated: int
    skipped: int


class ChatbotSmokeResult(Contract):
    ok: bool
    status: int | None = None
    latency_ms: int | None = None
    detail: str | None = None


class OpsProbe(Contract):
    ok: bool
    status: int | None = None


class OpsChatbotDependencies(Contract):
    redis: bool | None = None
    catalog: bool | None = None
    llm_configured: bool | None = None


class OpsChatbotRuntime(Contract):
    llm_model: str | None = None
    prompt_versions: dict[str, str] = Field(default_factory=dict)


class OpsChatbotTrafficTotals(Contract):
    requests: int = Field(ge=0)
    server_errors: int = Field(ge=0)
    average_latency_ms: Number | None = Field(default=None, ge=0)


class OpsChatbotTraffic(Contract):
    window_hours: Literal[24]
    regular: OpsChatbotTrafficTotals
    smoke: OpsChatbotTrafficTotals


class ModelUsage(Contract):
    calls: int = Field(ge=0)
    tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class OpsModelUsage(Contract):
    status: Literal["ready", "unconfigured", "unavailable"]
    usage: ModelUsage | None = None


class OpsChatbot(Contract):
    configured: bool
    base_url: str | None = None
    healthz: OpsProbe | None = None
    readyz: OpsProbe | None = None
    dependencies: OpsChatbotDependencies | None = None
    runtime: OpsChatbotRuntime | None = None
    traffic_status: Literal["ready", "unconfigured", "unavailable"] = "unconfigured"
    traffic: OpsChatbotTraffic | None = None
    langfuse_project_url: str | None = None
    error: str | None = None


class OpsSystem(Contract):
    env: str
    admin_enabled: bool
    alembic_head: str | None = None
    lip_eval_dir: str
    lip_eval_dir_exists: bool
    llm_configured: bool
    chatbot_base_url: str | None = None
    cors_origin_count: int
    mlflow_url: str | None = None
    mlflow_hint: str | None = None


class OpsMlflowTraining(Contract):
    started_at_ms: int
    status: str | None = None
    skip_reason: str | None = None
    offline_result: str | None = None
    baseline_ndcg_at_3: float | None = None
    candidate_ndcg_at_3: float | None = None
    baseline_hit_at_1: float | None = None
    candidate_hit_at_1: float | None = None
    dataset_sha256: str | None = None
    model_sha256: str | None = None
    baseline: str | None = None
    data_as_of: datetime | None = None
    rows: int | None = None
    development_rows: int | None = None
    validation_rows: int | None = None
    evaluation_rows: int | None = None


class OpsMlflowAb(Contract):
    started_at_ms: int
    experiment_id: str | None = None
    result: str | None = None
    a_sessions: int | None = None
    b_sessions: int | None = None
    a_purchase_rate: float | None = None
    b_purchase_rate: float | None = None
    purchase_lift: float | None = None
    start: datetime | None = None
    end: datetime | None = None
    a_purchases: int | None = None
    b_purchases: int | None = None
    purchase_lift_ci_low: float | None = None
    purchase_lift_ci_high: float | None = None


class OpsMlflow(Contract):
    status: Literal["ready", "unconfigured", "unavailable"]
    training: OpsMlflowTraining | None = None
    synthetic_training: OpsMlflowTraining | None = None
    ab: OpsMlflowAb | None = None


class OpsMlflowRun(Contract):
    run_id: str
    source: Literal["db", "synthetic"]
    training: OpsMlflowTraining | None = None
    ab: OpsMlflowAb | None = None


class SkinEvaluationResult(Contract):
    task: Literal["pore", "pigmentation", "wrinkle", "skin_type_roi", "acne"]
    target: str = Field(min_length=1)
    dataset: str = Field(min_length=1)
    checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    samples: int = Field(gt=0)
    accuracy: float = Field(ge=0, le=1)
    macro_f1: float = Field(ge=0, le=1)


class SkinEvaluation(Contract):
    version: Version
    report: str = Field(min_length=1)
    results: list[SkinEvaluationResult] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_tasks(self):
        if len({row.task for row in self.results}) != len(self.results):
            raise ValueError("Duplicate task in skin evaluation")
        return self


class SkinEvaluationHistory(Contract):
    status: Literal["ready", "unconfigured", "unavailable"]
    models: list[SkinEvaluation] = Field(default_factory=list)


class OpsMlflowHistory(Contract):
    status: Literal["ready", "unconfigured", "unavailable"]
    runs: list[OpsMlflowRun] = Field(default_factory=list)
    next_page_token: str | None = None
