import asyncio
import json
import logging
import re
import time
import unicodedata
from functools import partial
from hashlib import sha256
from typing import Annotated, Protocol
from uuid import UUID, uuid4

from fastapi import Depends
from pydantic import ValidationError

from app.clients.catalog_client import CatalogClient, get_catalog_client
from app.clients.llm_client import LlmClient, get_ar_llm_client, get_llm_client
from app.clients.skincare_recommendation_client import SkincareRecommendationClient
from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.core.graph import get_driver
from app.core.observability import catalog_tool_call_id
from app.repositories.ar_command_repository import MemoryArRequestRepository, get_ar_requests
from app.repositories.chat_session_repository import ChatSessionRepository, get_chat_sessions
from app.repositories.checkpoint_repository import CheckpointRepository
from app.repositories.graph_repository import GraphRepository
from app.repositories.owner_deletion_repository import legacy_owner_access
from app.repositories.session_input_guard_repository import SessionInputGuardRepository
from app.schemas.chat import (
    ArAckRequest,
    ArAdjustmentSnapshot,
    ArControlProposal,
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    ChatResponse,
    ChatSessionState,
    GraphProduct,
    IngredientFilter,
    PendingClarification,
    ProductRef,
)
from app.schemas.supervisor import (
    ConditionCheck,
    EvidenceRef,
    IngredientPlanCondition,
    IntentDecision,
    ResolvedContext,
    ScreenContext,
    SearchPlan,
    Sufficiency,
    SupervisorResult,
    TaskPlan,
    ToolResult,
)
from app.schemas.vishue_state import VishueState
from app.services import compound_consultation_graph as compound_graph
from app.services.ar_command_service import propose_ar_command
from app.services.ar_control_service import ArControlAgent
from app.services.beauty_consultation_service import (
    COMPARISON_SCREENS,
    TEXT,
    _explicit_krw_budget,
    _log_plan_rejection_diagnostic,
    _plan_diagnostic_snapshot,
    _resolve_product_reference,
    _shade_label,
    abandons_ingredient_goal,
    can_check_prior_moisturizing,
    direct_comparison,
    execute_beauty,
    interpret_beauty,
    refers_to_same_budget,
    skincare_reason_answer,
    validated_skincare_reason_rows,
)
from app.services.chat_session_service import load_session_scope, store_session_reply
from app.services.consultation_ab_service import ABReadConnector
from app.services.consultation_memory import (
    has_catalog_color_preference,
    inventory_mode,
    skincare_recommendation_request,
)
from app.services.g1_catalog_tool import G1CatalogTool
from app.services.g1_model_service import (
    DETAIL_TOOL,
    G1ModelTurn,
    _requires_catalog_search,
    choose_g1_turn,
    explain_general_question,
    requests_general_explanation,
)
from app.services.general_consultation_service import SYSTEM_PROMPT as SYSTEM_PROMPT
from app.services.general_consultation_service import build_messages as build_messages
from app.services.input_guard_caution_consultation import supports_caution_retrieval
from app.services.input_guard_gateway_service import InputGuardGateway
from app.services.input_guard_runtime_service import get_input_guard_gateway
from app.services.input_guard_service import GuardControlRejected
from app.services.knowledge_service import (
    EMBEDDING_MODEL,
    MODEL,
    configured_knowledge,
    consult_knowledge,
)
from app.services.nonpersistent_input_guard_service import answer_guarded_session
from app.services.product_consultation_graph import (
    DurableRuntime,
    SupervisorRuntime,
    durable_supervisor,
    product_supervisor,
)
from app.services.skincare_recommendation_tool import SkincareRecommendationTool
from app.services.specialist_read_runtime import SpecialistRuntime
from app.services.style_recipe_service import TEXT as STYLE_TEXT
from app.services.style_recipe_service import execute_style
from app.services.style_search_service import search_style
from app.services.unified_consultation_service import UnifiedConsultationService
from app.services.unified_request_preparation import (
    UnifiedRequestPreparation,
    configured_accounting,
    requires_legacy_context,
)

MAX_TERMS = 8
logger = logging.getLogger(__name__)
_WORD = re.compile(r"[\w가-힣ぁ-んァ-ン一-龥]{2,}")

# Route explicit G2 filter requests through the richer interpreter, not G1's first-search args.
_G2_FILTER = re.compile(r"매트|matte|제형|지속력|워터프루프|waterproof|글로시|벨벳|새틴", re.I)
_FILTER_CHANGE = re.compile(r"바꿔|바꾸|변경|조건|추천|찾아|골라|유지|빼|제외|말고")
_RESTORED_PRICE = re.compile(
    r"(?:\b([1-6])|(첫|두|세|네|다섯|여섯))\s*번(?:째)?\s*(?:제품|상품)\s*(?:의\s*)?(?:가격|얼마)"
)
_KOREAN_ORDINALS = ("첫", "두", "세", "네", "다섯", "여섯")


def _previous_ingredient_conditions(
    state: ChatSessionState, product_id: str, shade_id: str
) -> list[IngredientFilter]:
    try:
        previous = ChatResponse.model_validate(state.last_response)
    except ValidationError:
        return []
    conditions = []
    for result in previous.ingredient_results or []:
        if (
            result.product_id != product_id
            or result.shade_id != shade_id
            or not result.verified
            or not result.evidence_id
            or not result.source_version
            or not result.option_id
            or not any(
                ref.get("productId") == product_id
                and ref.get("shadeId") == shade_id
                and ref.get("evidenceId") == result.evidence_id
                and ref.get("sourceVersion") == result.source_version
                for ref in state.evidence_refs
            )
        ):
            continue
        for condition in result.conditions:
            if (
                condition.product_id == product_id
                and condition.shade_id == shade_id
                and condition.option_id == result.option_id
                and condition.evidence_id == result.evidence_id
            ):
                item = IngredientFilter(
                    ingredient_name=condition.ingredient_name, operator=condition.operator
                )
                if item not in conditions:
                    conditions.append(item)
    return conditions if len(conditions) <= 6 else []


def _restored_price_ordinal(request: ChatRequest, plan: SearchPlan) -> bool:
    references = _RESTORED_PRICE.findall(request.message)
    if (
        request.locale != "ko"
        or len(references) != 1
        or not request._historical_product_ids
        or request.style_context
        or request.screen_context
        or plan.intent not in {"price", "detail"}
        or plan.ordinal is None
        or plan.query is not None
        or plan.selection
        or plan.compare_ordinals
        or plan.ingredient_lookup
        or plan.ingredient_name
        or plan.ingredient_conditions
        or plan.unsupported_conditions
        or plan.price_basis not in {None, "catalog_reference"}
    ):
        return False
    digit, word = references[0]
    ordinal = int(digit) if digit else _KOREAN_ORDINALS.index(word) + 1
    return ordinal == plan.ordinal <= len(request._historical_product_ids)


def _g5_enabled() -> bool:
    return bool(getattr(get_settings(), "g5_enabled", False))


def _cancels_pending(message: str) -> bool:
    # Honor the last correction; a negated cancellation is not a cancellation.
    commands = list(
        re.finditer(
            r"(?:취소|그만)(?:(\s*(?:하지\s*(?:말고|말아|마|않\w*)|(?:는\s*)?안\s*\w*|말고))"
            r"|\s*(?:해(?:줘|주세요|요)?|하자|할게|할래|하고|해주세요)|(?=$|[.!?,。！？]))",
            message,
        )
    )
    return not bool(commands[-1].group(1)) if commands else bool(re.search(r"질문.*됐어", message))


def _normalize_previous_budget(message: str, slots: SearchPlan, *, has_previous: bool) -> None:
    if has_previous and slots.intent == "refine":
        budget = _explicit_krw_budget(message)
        if budget is not None:
            slots.max_price_krw = budget
            slots.unsupported_conditions = [
                item
                for item in slots.unsupported_conditions
                if not (
                    item.strip() in message
                    and re.fullmatch(
                        r"\s*(?:\d[\d,.]*(?:\s*[만천백십](?:\s*\d[\d,.]*)?)*|[만천])"
                        r"\s*원\s*(?:이하|미만)\s*",
                        item,
                    )
                    and _explicit_krw_budget(item) == budget
                )
            ]


_COUNT_WORDS = {
    "한": 1,
    "하나": 1,
    "두": 2,
    "둘": 2,
    "세": 3,
    "셋": 3,
    "네": 4,
    "넷": 4,
    "다섯": 5,
    "여섯": 6,
    "일곱": 7,
    "여덟": 8,
    "아홉": 9,
    "열": 10,
}
_COUNT_AMOUNT = r"(?:\d{1,3}|다섯|여섯|일곱|여덟|아홉|하나|한|두|둘|세|셋|네|넷|열)"
_COUNT_UNIT = rf"(?P<count>{_COUNT_AMOUNT})\s*(?:개|가지)\s*(?:만|를|을)?"
_COUNT_ACTION = (
    r"(?:보여\s*(?:줘|주세요|줘요|줄래요?)|"
    r"추천\s*(?:해\s*줘|해주세요|해줘|해요)|"
    r"골라\s*(?:줘|주세요|줄래요?)|찾아\s*(?:줘|주세요|줄래요?)|"
    r"뽑아\s*(?:줘|주세요)|선택\s*(?:해줘|해주세요))"
)
_COUNT_REQUEST = re.compile(rf"(?<![\w.+-]){_COUNT_UNIT}\s*{_COUNT_ACTION}")
_COUNT_CONDITION = re.compile(rf"\s*{_COUNT_UNIT}(?:\s*{_COUNT_ACTION})?[.!?]?\s*")


def _normalize_previous_product_count(message: str, slots: SearchPlan, *, can_limit: bool) -> None:
    matches = list(_COUNT_REQUEST.finditer(message)) if can_limit else []
    count = None
    if len(matches) == 1:
        raw = matches[0].group("count")
        count = _COUNT_WORDS.get(raw) if not raw.isdecimal() else int(raw)
        if count is not None and not 1 <= count <= 1000:
            count = None
    if count is None:
        if slots.requested_count is not None and not slots.unsupported_conditions:
            slots.unsupported_conditions = ["요청 상품 개수 확인 필요"]
        slots.requested_count = None
        return
    slots.requested_count = count
    retained = []
    for condition in slots.unsupported_conditions:
        match = _COUNT_CONDITION.fullmatch(condition)
        raw = match.group("count") if match else ""
        value = _COUNT_WORDS.get(raw) if raw and not raw.isdecimal() else int(raw or 0)
        if not (match and condition.strip() in message and value == count):
            retained.append(condition)
    slots.unsupported_conditions = retained


def _unsupported_g2_change(message: str, slots: SearchPlan) -> bool:
    if slots.unsupported_conditions:
        return True
    changing = slots.intent in {"search", "refine"} or bool(_FILTER_CHANGE.search(message))
    if changing and re.search(
        r"지속력|워터프루프|waterproof|글로시|벨벳|새틴|더\s*매트", message, re.I
    ):
        return True
    if changing and re.search(r"매트|matte|제형", message, re.I):
        if "texture" in slots.clear_filters and slots.texture is None:
            return False
        if slots.texture != "matte" or re.search(r"매트\s*(?:말고|아닌|제외)", message):
            return True
    # A refine with no representable change must not renew the result and claim a match.
    if re.search(r"다시\s*(?:추천|검색|찾아)", message):
        return False
    return slots.intent == "refine" and not (
        slots.clear_filters
        or any(
            value is not None
            for value in (
                slots.category,
                slots.max_price_krw,
                slots.price_basis,
                slots.fragrance_free,
                slots.moisturizing,
                slots.texture,
                slots.query,
                slots.requested_count,
            )
        )
        or slots.ingredient_conditions
        or slots.ingredient_name
        or (slots.product_requirement is not None and slots.product_requirement.operation != "keep")
        or refers_to_same_budget(message)
    )


class GraphReader(Protocol):
    async def find_products(self, terms: list[str], limit: int = 6) -> list[GraphProduct]: ...


class Completer(Protocol):
    @property
    def configured(self) -> bool: ...
    async def complete(self, messages: list[dict[str, str]]) -> str: ...


def extract_terms(message: str) -> list[str]:
    seen: dict[str, None] = {}
    for word in _WORD.findall(message.lower()):
        seen.setdefault(word, None)
    return list(seen)[:MAX_TERMS]


def resolve_context(req: ChatRequest) -> ResolvedContext:
    beauty, ar = req.chat_context, req.ar_context
    selection = ar.selection(ar.active_zone) if ar and ar.active_zone else None
    return ResolvedContext(
        style=req.style_context,
        message=req.message,
        request_type=req.request_type,
        screen=req.screen_context,
        candidate_ids=list(beauty.candidate_ids) if beauty else [],
        selected_product_id=selection.product_id
        if selection
        else (beauty.selected_product_id if beauty else None),
        selected_shade_id=selection.shade_id if selection else None,
        ar_state_version=ar.state_version if ar else None,
        has_beauty_context=beauty is not None,
        has_ar_context=ar is not None,
        has_ar_control=ar is not None and ar.control is not None,
    )


_SHOPPING = re.compile(r"추천|구매|recommend|buy|おすすめ|推荐|购买", re.I)
_LOOK_REFERENCE = re.compile(
    r"이\s*(?:룩|스타일)|\bthis (?:look|style)\b|このルック|这个妆容", re.I
)
_PRODUCT_FACT = re.compile(
    r"가격|얼마|성분|향료|비교|price|ingredient|fragrance|compare|価格|成分|比較|价格|香料|对比",
    re.I,
)
_KNOWLEDGE_TOPIC = re.compile(
    r"화장(?!실)|메이크업|색조|스킨케어|파운데이션|파데|쿠션|컨실러|코렉터|보정제|"
    r"\b립|틴트|파우더|블러셔|볼터치|[쉐셰]이?딩|마스카라|아이라이너|아이라인|섀도|"
    r"클렌징|폼\s*클렌저|세안제|선크림|자외선\s*차단|미백|발색|퍼프|스펀지|세럼|로션|에센스|"
    r"(?:눈가|피부)\s*젤|(?i:bb|cc)\s*크림|톤\s*업\s*크림|모공\s*프라이머|볼\s*색|"
    r"(?<![가-힣])(?:이마|코|광대|턱|볼|눈두덩)(?:에|는|쪽|의|위)?(?=[\s,.!?])"
    r"[^.!?]{0,15}하이라이트|토너[^.!?]{0,22}화장솜|"
    r"베이스(?=[^.!?]{0,24}(?:바르|바른|바를|펴|들뜨|밀리))"
)
_FACE_COVER = re.compile(
    r"(?:얼굴|볼|피부|실핏줄|흉터|여드름|백반증|홍조|다크\s*서클).*?(?:가리|가릴|커버|보정)"
)
_SOURCE_QUESTION = re.compile(r"연구|논문|설문|실험|시험|조사|자료|원문|시연|사례")
_KNOWLEDGE_FOLLOWUP = re.compile(
    r"^(?:그럼|그러면)(?:\s|[,，])|(?:^|\s)그\s+(?:논문|연구|자료|지표|방법|조건|부위|제품)"
    r"|(?:^|\s)(?:앞서|아까)\s*(?:말|언급|질문|본|보던)"
)
_PROTECTED_KNOWLEDGE_REQUEST = re.compile(
    r"가격|할인|최저가|재고|장바구니|전성분|성분표|배합표|제조번호|제조사|모델명|"
    r"얼마\s*(?:예요|에요|인가요|입니까|야|죠|해요|하나요|에\s*(?:팔|사|살))|"
    r"색\s*번호|호수|옵션|매출|결제|영수증|진단|치료|처방|"
    r"(?:성분|향료).{0,14}(?:들어\s*있|함유|포함\s*여부)"
)
_CURRENT_PRODUCT_CONTEXT = re.compile(
    r"현재|지금|요즘|요새|온라인몰|쇼핑몰|판매|납품|유통|매장|시판|출고|올라온"
)
_PRODUCT_IDENTITY_QUESTION = re.compile(
    r"(?:같은|동일한?)\s*(?:제품|상품|물건)(?!\s*(?:종류|유형|처럼))"
    r"|(?:제품|상품|물건)(?:이|과|이랑|하고)?\s*(?:같은|동일)"
    r"|(?:그|해당)\s*(?:제품|상품|물건)(?:이|과|이랑|하고)?\s*맞"
)
_GENERAL_INGREDIENT_QUESTION = re.compile(r"일반적|종류|원리|역할")
_UNMEASURED_VALUE = re.compile(r"실측값|(?:촬영|측정)[^.!?]{0,22}(?:없|안\s*했)")
_SHOPPING_ZONES = {
    "lip": r"립|입술 제품|lip(?:stick| product| tint)?|リップ|唇",
    "eye": r"아이라이너|아이섀도|마스카라|eyeliner|eyeshadow|mascara|アイシャドウ|眼影|眼线",
    "cheek": r"블러셔|볼터치|blush|チーク|腮红",
    "base": r"파운데이션|쿠션|foundation|ファンデ|粉底",
}


def look_shopping_category(message):
    if not _SHOPPING.search(message) or re.search(
        r"브러시|면봉|도구|brush|tool|綿棒|刷子|工具", message, re.I
    ):
        return None
    return next(
        (zone for zone, pattern in _SHOPPING_ZONES.items() if re.search(pattern, message, re.I)),
        None,
    )


def _look_search_followup(message: str) -> bool:
    # A price constraint can refine the previous search without a recommendation verb.
    upper_limit = re.search(
        r"\d[\d,만천백십\s]*(?:원|krw|won|ウォン|韩元)\s*(?:이하|미만|以下|以内)"
        r"|\b(?:under|at most|up to)\s*(?:(?:₩|krw\s*)\d[\d,]*|\d[\d,]*\s*(?:krw|won)\b)",
        message,
        re.I,
    )
    price_change = (
        re.search(r"\d", message)
        and re.search(
            r"원|이하|미만|예산|krw|won|under|budget|ウォン|以下|以内|预算|韩元", message, re.I
        )
        and re.search(
            r"바꿔|변경|낮춰|올려|맞춰|change|lower|raise|set|変更|変えて|改成|换成", message, re.I
        )
    )
    return bool(
        (upper_limit and not message.rstrip().endswith(("?", "？")))
        or price_change
        or (
            _SHOPPING.search(message)
            and re.search(
                r"다시|그중|아까|\bagain\b|\bfrom those\b|もう一度|もう一回|再推荐|重新推荐",
                message,
                re.I,
            )
        )
    )


def _grounded_look_query(message, look_title, query):
    if not query or not query.strip():
        return None

    def normalized(text):
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split())

    text, title, name = map(normalized, (message, look_title, query))
    text = re.sub(
        r"(?:룩|스타일)(?:의)?\s*(?:이름|제목)[이가은는]?\s+.+?(?:인데|이고|이라고|[,.!?])",
        " ",
        text,
    )
    if title:
        text = text.replace(title, " ")
    return query.strip() if name in text else None


def _explicit_protected_action(message):
    # Imperative boundaries exclude advice questions such as applying a method generally.
    message = compound_graph._CONDITION_CHANGE.sub("", message)
    return re.search(
        rf"(?:{compound_graph._ACTION.pattern})(?:\s*(?:줘|주세요|주고))?(?![가-힣])",
        message,
        re.I,
    )


def route_intent(context: ResolvedContext) -> IntentDecision:
    """Conservative routing hints; dedicated AR parsing still validates execution intent."""
    text = context.message.casefold()
    shopping = _SHOPPING.search(text)
    execution = compound_graph.EXECUTION_REQUEST.search(text)
    intent = "general"
    if context.request_type == "ar_command" and context.has_ar_control:
        intent = "ar"
    elif ((shopping and execution) or _explicit_protected_action(text)) and not (
        get_settings().g8_enabled and compound_graph.is_search_condition_change(context.message)
    ):
        intent = "compound"
    elif context.request_type == "ar_command":
        intent = "ar"
    elif context.style is not None and (
        look_shopping_category(text) or (context.has_beauty_context and _look_search_followup(text))
    ):
        intent = "product"
    elif context.request_type in {"beauty_consultation", "style_consultation"} and (
        (context.screen and context.screen.screen_id in COMPARISON_SCREENS)
        or (
            _PRODUCT_FACT.search(text)
            and (
                context.style is not None
                or (context.screen and context.screen.product_id)
                or context.selected_product_id
            )
        )
    ):
        intent = (
            "ingredient"
            if re.search(r"성분|향료|ingredient|fragrance|成分|香料", text)
            or (context.screen and context.screen.screen_id == "product-ingredient-comparison")
            else "product"
        )
    elif (
        context.request_type == "style_consultation"
        or context.style is not None
        or _LOOK_REFERENCE.search(text)
        or (
            context.request_type != "beauty_consultation"
            and re.search(r"레시피|스타일|이 룩|이 스타일|recipe|style|レシピ|妆容", text)
        )
    ):
        intent = "style"
    elif re.search(r"성분|ingredient|成分", text):
        intent = "ingredient"
    elif context.request_type == "beauty_consultation":
        intent = "product"
    return IntentDecision(intent=intent, request_type_hint=context.request_type)


def _prior_knowledge_context(req: ChatRequest) -> str:
    if not _KNOWLEDGE_FOLLOWUP.search(req.message.strip()):
        return ""
    followups = []
    for turn in reversed(req.recent_messages):
        if turn.role != "user":
            continue
        text = turn.text.strip()
        if (
            _SHOPPING.search(text)
            or _requires_catalog_search(text)
            or _PROTECTED_KNOWLEDGE_REQUEST.search(text)
            or _LOOK_REFERENCE.search(text)
        ):
            return ""
        # A follow-up mentioning a tool still needs its original topic and conditions.
        if _KNOWLEDGE_FOLLOWUP.search(text):
            followups.append(text)
            continue
        topic = _KNOWLEDGE_TOPIC.search(text) or _FACE_COVER.search(text)
        if topic or re.search(r"젤\s*크림", text):
            return "\n".join([text, *reversed(followups)])
        return ""
    return ""


def _is_knowledge_question(
    req: ChatRequest, context: ResolvedContext, decision: IntentDecision
) -> bool:
    # Keep selection capabilities and pending replies on the existing session path.
    if (
        req.locale != "ko"
        or context.style is not None
        or context.has_beauty_context
        or req.clarification_id is not None
        or (
            context.screen
            and (
                context.screen.product_id
                or context.screen.look_id
                or context.screen.style_id
                or context.screen.screen_id in COMPARISON_SCREENS
            )
        )
    ):
        return False

    prior = _prior_knowledge_context(req)
    free_chat = req.request_type == "chat" and decision.intent in {"general", "ingredient"}
    app_makeup = (
        req.request_type == "beauty_consultation"
        and (req.general_makeup or prior)
        and context.screen is None
        and decision.intent in {"product", "ingredient"}
    )
    if not (free_chat or app_makeup):
        return False

    message = context.message
    source_question = bool(_SOURCE_QUESTION.search(message))
    explains = requests_general_explanation(message)
    if (
        _SHOPPING.search(message)
        or _requires_catalog_search(message)
        or _PROTECTED_KNOWLEDGE_REQUEST.search(message)
        or (
            source_question
            and _CURRENT_PRODUCT_CONTEXT.search(message)
            and _PRODUCT_IDENTITY_QUESTION.search(message)
        )
    ):
        return False
    if not source_question:
        if _UNMEASURED_VALUE.search(message):
            return False
        if decision.intent == "ingredient" and not (
            explains and _GENERAL_INGREDIENT_QUESTION.search(message)
        ):
            return False

    return bool(
        (_KNOWLEDGE_TOPIC.search(message) or _FACE_COVER.search(message) or prior)
        and (
            source_question
            or _SOURCE_QUESTION.search(prior)
            or req.general_makeup
            or explains
            or re.search(
                r"[?？]|어떻|어디|어느|어떤|뭘|방법|주의|좋을까요|되나요|할까요|"
                r"잡아\s*줘(?:요)?[.!]?$|(?:인지|는지)\s*(?:궁금해|헷갈려)",
                message,
            )
        )
    )


def check_sufficiency(context: ResolvedContext, intent: IntentDecision) -> Sufficiency:
    # Missing AR slots are clarified by the existing AR Tool (same localized reasons).
    missing = []
    if intent.intent == "style" and context.style is None:
        missing.append("styleContext")
    if intent.intent == "ar":
        if not context.has_ar_context:
            missing.append("arContext")
        if not context.has_ar_control and (
            not context.selected_product_id or not context.selected_shade_id
        ):
            missing.append("productSelection")
    if (
        intent.slots
        and not context.has_beauty_context
        and (
            intent.slots.intent in {"detail", "price", "refine"} or intent.slots.scope == "previous"
        )
    ):
        missing.append("chatContext")
    return Sufficiency(ready=not missing, missing=missing)


def build_plan(
    context: ResolvedContext, intent: IntentDecision, sufficiency: Sufficiency
) -> TaskPlan:
    if intent.intent == "knowledge":
        return TaskPlan(tasks=["knowledge"])
    if intent.intent == "compound":
        return TaskPlan(stop_reason="compound_request_unsupported")
    if intent.intent == "ar":
        return TaskPlan(tasks=["ar_command"], stop_reason=None)
    if intent.intent == "style":
        return TaskPlan(
            tasks=["style"], stop_reason="clarify_in_tool" if not sufficiency.ready else None
        )
    if intent.slots and intent.slots.intent != "general":
        # The existing Beauty executor owns TTL, ordinal and localized clarification semantics.
        return TaskPlan(
            tasks=["beauty"], stop_reason=("clarify_in_tool" if not sufficiency.ready else None)
        )
    return TaskPlan(tasks=["graph_chat"])


def verify_response(
    req: ChatRequest,
    decision: IntentDecision,
    plan: TaskPlan,
    response: ChatResponse,
    result: ToolResult,
) -> ChatResponse:
    ids = [p.id for p in response.products]
    if response.style_recipe is not None:
        recipe, context = response.style_recipe, req.style_context
        if (
            result.tool != "style"
            or context is None
            or (recipe.kind, recipe.look_id) != (context.kind, context.look_id)
        ):
            raise ApiError(502, "Invalid style identity", "invalid_tool_result")
        if response.style_context is None or (
            response.style_context.recipe_id,
            response.style_context.recipe_version,
            response.style_context.current_step,
        ) != (recipe.recipe_id, recipe.recipe_version, recipe.current_step):
            raise ApiError(502, "Invalid style progress", "invalid_tool_result")
        if set(ids) != {p.product_id for p in recipe.products if p.product_id}:
            raise ApiError(502, "Invalid style products", "invalid_tool_result")
        for product in recipe.products:
            if product.ar_eligible and not any(
                (e.product_id, e.shade_id, e.verification)
                == (product.product_id, product.shade_id, "verified")
                for e in result.evidence
            ):
                raise ApiError(502, "Invalid style selection evidence", "invalid_tool_result")
    if ids != result.product_ids or len(ids) != len(set(ids)):
        raise ApiError(502, "Inconsistent product references", "invalid_tool_result")
    if any(e.product_id not in ids for e in result.evidence) and result.tool != "ar_command":
        raise ApiError(502, "Invalid product evidence", "invalid_tool_result")
    if response.evidence is not None and [e.product_id for e in response.evidence] != ids:
        raise ApiError(502, "Inconsistent catalog evidence", "invalid_tool_result")
    if result.action_proposed or result.application != "not_requested":
        raise ApiError(502, "Tool cannot declare app execution", "invalid_tool_result")
    if result.tool not in plan.tasks and plan.tasks:
        raise ApiError(502, "Unexpected tool", "invalid_tool_result")
    if response.result_type == "recommendations" and any(
        check.verdict == "NOT_MATCH" for check in result.conditions
    ):
        raise ApiError(502, "Recommendation violates filters", "invalid_tool_result")
    if (
        result.tool == "beauty"
        and response.chat_context is not None
        and any(pid not in response.chat_context.candidate_ids for pid in ids)
    ):
        raise ApiError(502, "Product outside candidate list", "invalid_tool_result")
    if response.ar_result is not None:
        if req.request_type != "ar_command" or result.tool != "ar_command":
            raise ApiError(502, "Unexpected AR result", "invalid_tool_result")
        if response.ar_result.request_id != req.request_id:
            raise ApiError(502, "Unexpected AR request ID", "invalid_tool_result")
        proposal = response.ar_result.action_proposal
        if proposal:
            ctx = req.ar_context
            if ctx is None or proposal.expected_state_version != ctx.state_version:
                raise ApiError(502, "Invalid AR proposal context", "invalid_tool_result")
            if isinstance(proposal, ArControlProposal):
                if (
                    ctx.control is None
                    or proposal.choice not in ctx.control.choices
                    or proposal.session_id != ctx.session_id
                ):
                    raise ApiError(502, "Invalid AR control proposal", "invalid_tool_result")
            else:
                selection = ctx.selection(proposal.zone)
                if (
                    ctx.control is not None
                    or selection is None
                    or proposal.product_id != selection.product_id
                    or proposal.shade_id != selection.shade_id
                ):
                    raise ApiError(502, "Invalid AR proposal context", "invalid_tool_result")
            result.action_proposed = True
            result.application = "awaiting_app_ack"
    response.supervisor = SupervisorResult(
        intent=decision,
        plan=plan,
        result=result,
        unavailable_tools=[] if _g5_enabled() else ["knowledge"],
    )
    return response


class ChatService:
    """Retrieves product candidates and asks the LLM to answer the user's question."""

    def __init__(
        self,
        graph: GraphReader | None,
        llm: Completer,
        catalog=None,
        requests=None,
        sessions=None,
        ar_llm: Completer | None = None,
        *,
        skincare: SkincareRecommendationTool | None = None,
        ab_reads: ABReadConnector | None = None,
        unified: UnifiedConsultationService | None = None,
        input_guard: InputGuardGateway | None = None,
    ) -> None:
        if ab_reads is not None and unified is not None:
            raise ValueError("Choose exactly one consultation comparison arm")
        self._graph = graph
        self._llm = llm
        self._ar_llm = ar_llm or llm
        self._ar_agent = ArControlAgent(self._ar_llm, requests)
        self._catalog = catalog
        self._requests = requests
        self._sessions = sessions
        self._skincare = skincare
        self._ab_reads = ab_reads
        self._unified = unified
        self._input_guard = input_guard

    async def _try_ab_read(self, req, principal_key, boundary, *, capability=None, pending=None):
        from app.services.memory_registry import is_explicit_request

        if (
            self._ab_reads is None
            or req.request_type == "ar_command"
            or req.ar_context is not None
            or _explicit_protected_action(req.message)
            or is_explicit_request(req.message)
        ):
            return None
        return await self._ab_reads.answer(
            req, principal_key, boundary, capability=capability, pending=pending
        )

    def supports_guard_caution(self, request: ChatRequest) -> bool:
        return (
            request.locale == "ko"
            and request.request_type in {"chat", "beauty_consultation", "knowledge_consultation"}
            and not request.guard_safety_only
            and request.ar_context is None
            and request.screen_context is None
            and supports_caution_retrieval(get_settings())
        )

    async def answer(self, req: ChatRequest, principal_key: str | None = None) -> ChatResponse:
        if self._input_guard is not None:
            if req.conversation_id is not None or req._g7_execution is not None:
                raise ApiError(503, "Persistent Guard unavailable", "guard_context_unavailable")
            try:
                return await answer_guarded_session(self, req, principal_key)
            except GuardControlRejected:
                raise ApiError(
                    503,
                    "Guard context unavailable",
                    "guard_context_unavailable",
                ) from None
        if req.guard_context is not None or req.guard_safety_only or req.ar_source is not None:
            raise ApiError(503, "Guard is not configured", "guard_storage_unavailable")
        return await self._answer_consultation(req, principal_key)

    async def _answer_consultation(self, req, principal_key):
        from app.services.consultation_parent_graph import wants_explanation
        from app.services.consultation_result_service import finalize_result
        from app.services.consultation_state_contract import state_writing_enabled
        from app.services.memory_registry import is_explicit_request

        protected = (
            req.request_type == "ar_command"
            or req.ar_context is not None
            or _explicit_protected_action(req.message)
            or is_explicit_request(req.message)
        )
        if (
            req._server_consultation_state is not None
            and not protected
            and (self._unified is None or not state_writing_enabled(get_settings()))
        ):
            raise ApiError(
                409,
                "Stored context requires revalidation",
                "consultation_state_transition_required",
            )

        legacy_context = (
            self._unified is not None and not protected and requires_legacy_context(req)
        )
        native_ref = (
            self._unified is not None
            and not protected
            and req._server_consultation_state is None
            and req.chat_context is not None
            and req.chat_context.session is not None
        )
        loaded = None
        if legacy_context or native_ref:
            if not principal_key or not principal_key.startswith(("user:", "guest:")):
                raise ApiError(401, "Chat principal required", "consultation_principal_required")
            receipt = req._g7_execution
            if receipt is not None:
                if (
                    not principal_key.startswith("user:")
                    or receipt.owner_id != principal_key.removeprefix("user:")
                    or receipt.conversation_id != req.conversation_id
                    or receipt.request_id != req.request_id
                ):
                    raise ApiError(
                        409,
                        "Conversation scope changed",
                        "conversation_needs_revalidation",
                    )
                await receipt.check_active()
            if req.chat_context is not None and req.chat_context.session is not None:
                if self._sessions is None:
                    raise ApiError(503, "Chat session is unavailable", "chat_session_unavailable")
                loaded = await load_session_scope(
                    req,
                    principal_key,
                    self._sessions,
                    consider_compound=True,
                    owner_access=legacy_owner_access,
                )
                if loaded.replayed is not None:
                    if receipt is not None:
                        await receipt.check_active()
                    return loaded.replayed
                if loaded.state is None:
                    raise ApiError(409, "Chat session changed", "chat_session_conflict")
                restored = req.model_copy(deep=True)
                restored.chat_context = loaded.state.context.model_copy(deep=True)
                legacy_context = legacy_context or requires_legacy_context(restored)
            if legacy_context and receipt is None:
                from app.services.conversation_context import revalidate_request

                # Validate the supplied identity without rewriting the request or its replay hash.
                await revalidate_request(self, req.model_copy(deep=True))
            elif receipt is not None:
                await receipt.check_active()

        if (
            req.style_search
            and not protected
            and not _requires_catalog_search(req.message)
            and not wants_explanation(req.message)
            and req._g7_execution is None
            and req.conversation_id is None
            and req._server_consultation_state is None
        ):
            return finalize_result(await search_style(req, self._catalog, self._llm))

        if self._unified is not None and not protected and not legacy_context:
            return await self._unified.answer(
                req, principal_key, sessions=self._sessions, owner_access=legacy_owner_access
            )

        if (
            legacy_context
            and loaded is not None
            and loaded.state is not None
            and req.request_type in {"chat", "beauty_consultation"}
            and req.style_context is None
            and not req.style_search
            and not req.style_conditions
            and not req.previous_style_candidates
            and req.previous_style_selection is None
            and req.excluded_style is None
            and not (
                req.screen_context and (req.screen_context.look_id or req.screen_context.style_id)
            )
            and all(
                item is None
                for item in (
                    req._consultation_parent,
                    req._compound_context,
                    req._owned_look_context,
                    req._product_style_context,
                )
            )
        ):
            # A validated native session owns this follow-up; it is not an empty G8 plan.
            restored = req.model_copy(deep=True)
            restored.chat_context = loaded.state.context.model_copy(deep=True)
            previous = loaded.state.context.compound
            return finalize_result(
                await self._answer_session(
                    req,
                    principal_key,
                    consider_compound=compound_graph.may_plan(
                        restored, previous=previous is not None, product_owner=previous is None
                    ),
                )
            )

        response = finalize_result(await self._answer(req, principal_key))
        if (
            not getattr(get_settings(), "g8_enabled", False)
            and req._consultation_parent is not None
        ):
            # Preserve saved context without applying its execution state to this answer.
            response._consultation_parent = req._consultation_parent
            response._owned_look_context = req._owned_look_context
            response._product_style_context = req._product_style_context
        return response

    async def _answer(self, req: ChatRequest, principal_key: str | None = None) -> ChatResponse:
        from app.services.consultation_intent_service import prepare_entry
        from app.services.product_style_consultation_service import try_product_style

        context = resolve_context(req)
        decision = route_intent(context)
        if (
            decision.intent == "compound"
            and _explicit_protected_action(req.message)
            and not (
                _SHOPPING.search(req.message)
                and compound_graph.EXECUTION_REQUEST.search(req.message)
            )
        ):
            response = await self._execute_turn(
                req, decision, TaskPlan(stop_reason="compound_request_unsupported")
            )
            response._consultation_parent = req._consultation_parent
            response._owned_look_context = req._owned_look_context
            response.chat_context, response.style_context = req.chat_context, req.style_context
            if req.request_type == "style_consultation":
                response.style_status = "unsupported"
            return response
        g8_enabled = getattr(get_settings(), "g8_enabled", False)
        if g8_enabled and req.request_type != "ar_command":
            req._parent_deadline = time.monotonic() + get_settings().g8_deadline_seconds
        control = await prepare_entry(req, self._llm) if g8_enabled else None
        if control is not None:
            return control
        from app.services.consultation_parent_graph import run_id_tasks

        async def dispatch(capability, child):
            return await self._dispatch_parent_read(capability, child, principal_key=principal_key)

        delegated = (
            await run_id_tasks(req, dispatch if self._ab_reads else self._dispatch_parent_read)
            if g8_enabled
            else None
        )
        if delegated is not None:
            return delegated
        intent = req._parent_intent if g8_enabled else None
        if (
            g8_enabled
            and req._consultation_parent
            and req._consultation_parent.execution_state == "cancelled"
            and req.request_type != "ar_command"
            and req.ar_context is None
            and not (intent and intent.action in {"resume", "delegate"})
        ):
            from app.services.consultation_intent_service import control_response

            return control_response(req, "중단한 상담을 다시 이어갈까요?", clarification=True)
        if intent and intent.action in {"retry", "resume"} and intent.targets == ["skin"]:
            task = next(t for t in req._consultation_parent.tasks if t.goal == "skin")
            req = req.model_copy(update={"message": task.objective})
        if req.style_context is not None or req.style_search:
            linked = await self._try_ab_read(req, principal_key, "style")
            if linked is not None:
                return linked
        mixed_read = await try_product_style(req, self._catalog, self._llm)
        if mixed_read is not None:
            return mixed_read
        if req.style_search:
            return await search_style(req, self._catalog, self._llm)
        explicit_knowledge = req.request_type == "knowledge_consultation"
        if explicit_knowledge:
            # A knowledge hint must pass the same tool and session guards as ordinary chat.
            req = req.model_copy(update={"request_type": "chat"})
        context = resolve_context(req)
        decision = route_intent(context)
        if not explicit_knowledge and decision.intent not in {"ar", "compound"}:
            from app.services.consultation_parent_graph import try_owned_look

            owned_look = await try_owned_look(req, self._catalog, llm=self._llm)
            if owned_look is not None:
                return owned_look
        session_ref = req.chat_context.session if req.chat_context else None
        if (
            not explicit_knowledge
            and decision.intent not in {"ar", "style"}
            and not (req._parent_intent and req._parent_intent.action == "delegate")
            and (
                compound_graph.may_plan(req, previous=bool(req._compound_context or session_ref))
                or (req._parent_replan and "skin" in req._parent_replan["updated"])
            )
        ):
            if self._sessions is not None and principal_key:
                return await self._answer_session(req, principal_key, consider_compound=True)
            if session_ref:
                raise ApiError(503, "Chat session is unavailable", "chat_session_unavailable")
            response = await self._try_ab_read(req, principal_key, "skin", capability="skin")
            if response is None:
                response = await self._try_compound(req, context, decision, req._compound_context)
            if response is not None:
                return response
        return await self._answer_single(req, principal_key, context, decision, explicit_knowledge)

    async def _dispatch_parent_read(self, capability, req, *, principal_key=None):
        """Reuse specialist entry points, never recurse into ConversationService or save."""
        linked = await self._try_ab_read(req, principal_key, "parent", capability=capability)
        if linked is not None:
            return linked
        if capability == "knowledge":
            recipes = [r.style_recipe for r in req._parent_sources.values() if r.style_recipe]
            if recipes:
                result = await consult_knowledge(
                    req.message,
                    prior_user_context=json.dumps(
                        {"styleRecipe": recipes[0].model_dump(mode="json", by_alias=True)},
                        ensure_ascii=False,
                    ),
                )
            else:
                result = await consult_knowledge(req.message)
            return ChatResponse(answer=result.answer, products=[], knowledge=result.reply)
        if capability == "product":
            plan = await interpret_beauty(req, self._llm)
            result = await execute_beauty(req, plan, self._catalog, skincare=self._skincare)
            if (
                result is not None
                and result._product_assessment is None
                and req._product_requirement
                and req._product_requirement.kind
                and result.result_type != "clarification"
            ):
                from app.services.product_search_contract import missing_assessment

                result = ChatResponse(
                    answer={
                        "ko": (
                            "이 조회 경로에서는 요청하신 상품 종류를 확인하지 못했어요. "
                            "조건에 맞는 상품으로 확정해 추천하기 어려워요."
                        ),
                        "en": "This search could not verify the requested product type.",
                        "ja": "この検索ではご希望の商品種類を確認できませんでした。",
                        "zh": "本次查询无法核实所需商品类型。",
                    }[req.locale],
                    products=[],
                )
                result._product_assessment = missing_assessment(req._product_requirement)
            return result or ChatResponse(
                answer="찾을 상품이나 비교 대상을 알려주세요.",
                products=[],
                result_type="clarification",
            )
        if capability == "style":
            return await search_style(req, self._catalog, self._llm)
        if capability == "owned_look":
            from app.services.owned_look_consultation_service import execute_owned_look

            req._owned_look_goal_followup = True
            req._owned_look_llm = self._llm
            return await execute_owned_look(req, self._catalog)
        if capability == "skin":
            choice = await compound_graph.interpret(req, self._llm, req._compound_context)
            if (
                choice is None
                or choice.action not in {"start", "refine"}
                or choice.scope != "consultation"
            ):
                return ChatResponse(
                    answer=choice.question
                    if choice and choice.scope == "consultation" and choice.action == "clarify"
                    else "피부 관리 목표와 원하는 상품 조건을 알려주세요.",
                    products=[],
                    result_type="clarification",
                )
            return await compound_graph.run_compound(
                choice.goal,
                choice.question,
                self._skincare,
                self._catalog,
                previous=req._compound_context,
                reuse_candidates=compound_graph.can_reuse_candidates(
                    choice.goal, req._compound_context
                ),
                deadline=req._parent_deadline,
                llm=self._llm,
                knowledge_action=choice.knowledge_action,
                remove_knowledge_ingredients=choice.remove_knowledge_ingredients,
            )
        raise ValueError("Unsupported parent capability")

    async def _answer_single(self, req, principal_key, context, decision, explicit_knowledge):
        if explicit_knowledge and _is_knowledge_question(req, context, decision):
            linked = await self._try_ab_read(req, principal_key, "single", capability="knowledge")
            if linked is not None:
                return linked
            return await self._run_supervisor(
                req, context, decision.model_copy(update={"intent": "knowledge"})
            )
        if (
            not explicit_knowledge
            and req.request_type in {"chat", "beauty_consultation"}
            and decision.intent in {"general", "product", "ingredient"}
            and inventory_mode(req) is not None
        ):
            if not self._llm.configured:
                raise ApiError(503, "Chatbot is not configured", "chatbot_unavailable")
            slots = await self._interpret_beauty(req)
            decision = decision.model_copy(update={"intent": "product", "slots": slots})
            return await self._execute_turn(req, decision, TaskPlan(tasks=["beauty"]))
        # Explicit shopping with an applicable preference uses the existing shopping path.
        if (
            req.request_type == "chat"
            and req.style_context is None
            and decision.intent in {"general", "product", "ingredient"}
            and (
                (
                    req.locale == "ko"
                    and get_settings().g1_supervisor_enabled
                    and self._sessions is not None
                )
                or (
                    not explicit_knowledge
                    and req.screen_context is None
                    and _SHOPPING.search(req.message)
                    and (
                        (
                            self._skincare is not None
                            and skincare_recommendation_request(req) is not None
                        )
                        or has_catalog_color_preference(req)
                    )
                )
            )
        ):
            req = req.model_copy(update={"request_type": "beauty_consultation"})
            context = resolve_context(req)
            decision = route_intent(context)
        if req.request_type == "style_consultation" and decision.intent in {
            "product",
            "ingredient",
        }:
            req = req.model_copy(update={"request_type": "beauty_consultation"})
            context = resolve_context(req)
            decision = route_intent(context)
        if (
            req.request_type == "beauty_consultation"
            and decision.intent != "style"
            and self._sessions is not None
        ):
            return await self._answer_session(req, principal_key)
        linked = await self._try_ab_read(req, principal_key, "single")
        if linked is not None:
            return linked
        if req.request_type == "ar_command":
            if not principal_key or req.request_id is None:
                raise ApiError(503, "AR request storage is unavailable", "ar_requests_unavailable")
            if req._input_guard_pending is not None:
                # Only the guarded route owns a Redis reservation and a verified AR source.
                if self._input_guard is None or self._sessions is None or req.ar_source is None:
                    raise ApiError(
                        503, "Guarded AR storage unavailable", "guard_storage_unavailable"
                    )
                return await self._run_supervisor(req, context, decision, ar_owner=principal_key)
            if get_settings().is_production or self._requests is None:
                raise ApiError(503, "AR request storage is unavailable", "ar_requests_unavailable")
            fingerprint = sha256(req.model_dump_json().encode("utf-8")).hexdigest()
            return await self._requests.run(
                principal_key,
                req.request_id,
                fingerprint,
                lambda: self._run_supervisor(req, context, decision, ar_owner=principal_key),
            )
        return await self._run_supervisor(req, context, decision)

    async def _interpret_beauty(self, req, *, pending=None):
        previous = req.chat_context
        followup = bool(previous and _look_search_followup(req.message))
        category = look_shopping_category(req.message) if req.style_context else None
        if req.style_context and followup and not category:
            category = previous.filters.category
        if not category:
            return await interpret_beauty(req, self._llm, pending=pending)
        if self._catalog is None:
            raise ApiError(503, "Catalog is not configured", "catalog_unavailable")
        style = req.style_context
        try:
            look = await self._catalog.get_style_look(style.kind, style.look_id)
        except UpstreamError as exc:
            raise ApiError(502, "Look is temporarily unavailable", "upstream_error") from exc
        if look is None or look.id != style.look_id:
            raise ApiError(404, "Look is unavailable", "style_look_not_found")
        profile = {
            "title": look.title,
            "category": category,
            "basis": "catalog metadata; not video analysis",
        }
        plan = await interpret_beauty(req, self._llm, profile)
        if plan.intent not in {"search", "refine"}:
            plan = plan.model_copy(
                update={
                    "intent": "search",
                    "scope": "catalog",
                    "ordinal": None,
                    "selection": None,
                    "compare_ordinals": [],
                }
            )
        if followup:
            plan = plan.model_copy(update={"intent": "refine", "scope": "previous"})
        elif not previous and plan.scope == "previous":
            plan = plan.model_copy(update={"intent": "search", "scope": "catalog"})
        query = _grounded_look_query(req.message, look.title, plan.query)
        return plan.model_copy(update={"category": category, "query": query})

    async def _try_compound(self, req, context, decision, previous, *, product_context=None):
        deadline = req._parent_deadline or time.monotonic() + get_settings().g8_deadline_seconds
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                choice = (
                    await compound_graph.interpret(req, self._llm, previous)
                    if product_context is None
                    else await compound_graph.interpret(
                        req, self._llm, previous, product_context=product_context
                    )
                )
        except TimeoutError as exc:
            raise ApiError(504, "Consultation planning timed out", "compound_plan_timeout") from exc
        if choice is None:
            return None
        active_previous = previous if choice.action == "refine" else None

        async def execute(_req, _decision, _plan):
            if choice.scope != "consultation":
                return await self._execute_turn(
                    req,
                    decision.model_copy(update={"intent": "compound"}),
                    TaskPlan(stop_reason="compound_request_unsupported"),
                )
            if choice.action == "knowledge":
                response = await self._execute_turn(
                    req.model_copy(update={"message": choice.question}),
                    decision.model_copy(update={"intent": "knowledge"}),
                    TaskPlan(tasks=["knowledge"]),
                )
                if choice.unsupported_product_conditions:
                    response.answer += (
                        "\n\n요청하신 상품 조건("
                        + ", ".join(choice.unsupported_product_conditions)
                        + ")은 현재 상품 검색에서 확인할 수 없어 추천을 연결하지 못했어요."
                    )
                return response
            if choice.action == "clarify":
                return ChatResponse(
                    answer=choice.question, products=[], result_type="clarification"
                )
            return await compound_graph.run_compound(
                choice.goal,
                choice.question,
                self._skincare,
                self._catalog,
                previous=previous,
                reuse_candidates=bool(
                    compound_graph.can_reuse_candidates(choice.goal, active_previous)
                ),
                deadline=deadline,
                llm=self._llm,
                knowledge_action=choice.knowledge_action,
                remove_knowledge_ingredients=choice.remove_knowledge_ingredients,
            )

        async def coordinated(*_):
            from app.services.consultation_parent_graph import run_parent

            if choice.scope != "consultation":
                return await execute(req, decision, None)
            return await run_parent(req, "skin", lambda: execute(req, decision, None))

        if req._g7_execution is not None:
            runtime = SupervisorRuntime(req, context, lambda *_: TaskPlan(), coordinated)
            return await self._run_durable(req._g7_execution, runtime, decision)
        return await coordinated()

    @staticmethod
    async def _run_durable(execution, supervisor_runtime, decision):
        repository = CheckpointRepository(get_settings().chat_database_url)
        async with repository.fresh_writer(
            execution.thread_id,
            execution.conversation_id,
            execution.owner_id,
            execution.request_id,
        ) as writer:
            runtime = DurableRuntime(supervisor_runtime, decision)
            await durable_supervisor(writer).ainvoke(
                {"request_id": str(execution.request_id), "execution_status": "new"},
                config={"configurable": {"thread_id": str(execution.thread_id)}},
                context=runtime,
            )
            if runtime.response is None:
                raise ValueError("Missing graph response")
            execution.checkpoint_id = await writer.completed_id(execution.request_id)
            return runtime.response

    async def _run_supervisor(
        self,
        req: ChatRequest,
        context: ResolvedContext,
        decision: IntentDecision,
        *,
        thread_id: UUID | None = None,
        request_id: UUID | None = None,
        model_turn: G1ModelTurn | None = None,
        ar_owner: str | None = None,
    ) -> ChatResponse:
        if decision.intent == "knowledge":
            return await self._execute_turn(req, decision, self._plan_turn(context, decision))
        # AR can clarify missing selection without an LLM.
        if (
            not self._llm.configured
            and req.request_type != "ar_command"
            and req.request_type != "style_consultation"
            and decision.intent != "style"
        ):
            raise ApiError(503, "Chatbot is not configured", "chatbot_unavailable")
        use_graph = (
            req.request_type in {"chat", "beauty_consultation"}
            and decision.intent in {"general", "product", "ingredient"}
            and req.style_context is None
            and get_settings().g1_supervisor_enabled
        )
        if (
            use_graph
            and model_turn is None
            and decision.slots is None
            and thread_id is None
            and req.chat_context is None
        ):
            model_turn = await self._choose_g1_turn(req)
        if model_turn is not None:
            decision.slots = model_turn.plan
        free_category = None
        free_detail = False
        if use_graph and req.locale == "ko" and req.request_type == "chat":
            if not re.search(r"추천\s*(?:하지\s*마|말고|없이)|추천은\s*(?:빼|안)", req.message):
                free_category = look_shopping_category(req.message)
            free_detail = bool(
                req.screen_context
                and req.screen_context.product_id
                and re.search(r"색상|호수|색깔|가격|얼마|성분|향료", req.message)
            )
        if (free_category or free_detail) or (
            req.request_type == "beauty_consultation"
            and decision.intent
            not in {
                "compound",
                "style",
            }
        ):
            if self._catalog is None:
                raise ApiError(503, "Catalog is not configured", "catalog_unavailable")
            try:
                if decision.slots is None:
                    decision.slots = await self._interpret_beauty(req)
            except ApiError as exc:
                exc.supervisor_result = ToolResult(tool="beauty", status="error", reason=exc.code)
                raise
            if (
                model_turn is None
                and decision.slots.intent == "general"
                and (free_category or free_detail)
            ):
                decision.slots = decision.slots.model_copy(
                    update={
                        "intent": "detail" if free_detail else "search",
                        "category": free_category,
                    }
                )
            if decision.slots.intent != "general":
                decision.intent = "ingredient" if decision.intent == "ingredient" else "product"
        if use_graph:
            slots = decision.slots
            g1_catalog = bool(
                req.locale == "ko"
                and thread_id is None
                and slots
                and slots.scope == "catalog"
                and not slots.compare_ordinals
                and not direct_comparison(req, slots)
                and (
                    (slots.intent == "search" and req.chat_context is None)
                    or (
                        slots.intent in {"detail", "price"}
                        and req.screen_context
                        and req.screen_context.product_id
                    )
                )
            )
            state = VishueState(
                turn_id=uuid4(),
                request_id=request_id or req.request_id,
                thread_id=thread_id,
                result_set_id=context.result_set_id,
                state_version=context.session_version,
                locale=req.locale,
                decision=decision,
            )
            supervisor_runtime = SupervisorRuntime(
                req,
                context,
                self._plan_turn,
                partial(self._execute_turn, g1_catalog=g1_catalog, model_turn=model_turn),
            )
            execution = req._g7_execution
            if execution is not None:
                return await self._run_durable(execution, supervisor_runtime, decision)
            output = await product_supervisor.ainvoke(
                state,
                context=supervisor_runtime,
            )
            return output["response"]
        return await self._execute_turn(
            req, decision, self._plan_turn(context, decision), ar_owner=ar_owner
        )

    async def _choose_g1_turn(self, req: ChatRequest) -> G1ModelTurn | None:
        complete = getattr(self._llm, "complete_with_tools", None)
        if req.locale != "ko" or not get_settings().g1_supervisor_enabled or complete is None:
            return None
        if not self._llm.configured:
            raise ApiError(503, "Chatbot is not configured", "chatbot_unavailable")
        return await choose_g1_turn(req, complete)

    @staticmethod
    def _plan_turn(context: ResolvedContext, decision: IntentDecision) -> TaskPlan:
        return build_plan(context, decision, check_sufficiency(context, decision))

    async def _execute_turn(
        self,
        req: ChatRequest,
        decision: IntentDecision,
        plan: TaskPlan,
        *,
        g1_catalog=False,
        model_turn: G1ModelTurn | None = None,
        ar_owner: str | None = None,
    ) -> ChatResponse:
        tool = (
            plan.tasks[0] if plan.tasks else "ar_command" if decision.intent == "ar" else "beauty"
        )
        try:
            if model_turn and model_turn.answer is not None:
                response = ChatResponse(answer=model_turn.answer, products=[])
                result = ToolResult(tool="graph_chat", status="success")
            elif g1_catalog and tool == "beauty":
                catalog = G1CatalogTool(self._catalog, decision.slots.query or "")
                token = catalog_tool_call_id.set(model_turn.tool_call_id if model_turn else None)
                try:
                    response = await execute_beauty(
                        req, decision.slots, catalog, g1=True, skincare=self._skincare
                    )
                finally:
                    catalog_tool_call_id.reset(token)
                if response is None or response.tool_result is None:
                    raise ApiError(502, "Missing catalog result", "invalid_tool_result")
                if (
                    decision.slots.intent == "search"
                    and model_turn
                    and requests_general_explanation(req.message)
                ):
                    explanation = await explain_general_question(req, self._llm)
                    response.answer = f"{explanation}\n\n{response.answer}"
                result = response.tool_result
            else:
                if model_turn and model_turn.tool_call_id:
                    raise ApiError(502, "Unsupported G1 tool route", "invalid_tool_result")
                response, result = await self.execute_tool(req, decision, plan, ar_owner=ar_owner)
            response = verify_response(req, decision, plan, response, result)
            if model_turn and model_turn.tool_call_id:
                logger.info(
                    "g1_catalog_tool_result",
                    extra={
                        "tool_call_id": model_turn.tool_call_id,
                        "tool_name": (
                            "catalog.get_product_detail"
                            if model_turn.tool_name == DETAIL_TOOL
                            else "catalog.search_options"
                            if response.option_search is not None
                            else "catalog.search_products"
                        ),
                        "result_type": response.result_type,
                        "product_ids": result.product_ids,
                    },
                )
            return response
        except UpstreamError as exc:
            error = ApiError(502, "Chatbot is temporarily unavailable", "upstream_error")
            error.supervisor_result = ToolResult(tool=tool, status="error", reason="upstream_error")
            raise error from exc
        except ApiError as exc:
            exc.supervisor_result = ToolResult(
                tool=tool,
                status="error",
                reason=exc.code,
                conditions=[ConditionCheck(condition="tool", verdict="ERROR", reason=exc.code)],
            )
            raise

    @staticmethod
    def _cached_session_response(state):
        response = ChatResponse.model_validate(state.last_response)
        response.supervisor = state.last_supervisor
        response.tool_result = state.last_tool_result
        return response

    async def _validate_session_context(self, context, incoming, screen, *, select_screen=False):
        original_ids = set(context.candidate_ids)
        ids = list(dict.fromkeys(context.candidate_ids + context.scope_ids))
        if len(ids) > 6:
            raise ApiError(422, "Invalid candidate scope", "invalid_chat_selection")
        rows = await self._catalog.search_products(ids=ids) if ids else []
        products = {p.id: p for p in rows if p.id in ids}
        if len(products) != len(ids):
            raise ApiError(422, "Catalog candidates changed; search again", "chat_catalog_changed")
        for option in context.option_scope or []:
            product = products.get(option.product_id)
            if (
                product is None
                or not option.option_id
                or (
                    option.shade_id not in {s.id for s in product.shades}
                    if product.shades
                    else option.shade_id is not None
                )
            ):
                raise ApiError(422, "Catalog option scope changed", "chat_catalog_changed")
        for pid, sid in context.shade_selections.items():
            if pid not in products or not any(s.id == sid for s in products[pid].shades):
                raise ApiError(422, "Catalog shade changed", "chat_catalog_changed")
        if screen and screen.product_id:
            product = products.get(screen.product_id) or await self._catalog.get_product(
                screen.product_id
            )
            if (
                product is None
                or product.id != screen.product_id
                or (screen.shade_id and not any(s.id == screen.shade_id for s in product.shades))
            ):
                raise ApiError(422, "Invalid screen selection", "invalid_chat_selection")
            products[product.id] = product
            if select_screen and product.id not in context.candidate_ids:
                context.candidate_ids = [product.id]
                context.scope_ids = [product.id]
                context.option_scope = None
                context.selected_product_id = product.id
                context.shade_selections = {product.id: screen.shade_id} if screen.shade_id else {}
        if incoming:
            if incoming.selected_product_id:
                if incoming.selected_product_id in context.candidate_ids:
                    context.selected_product_id = incoming.selected_product_id
                elif incoming.selected_product_id not in original_ids and (
                    not screen or incoming.selected_product_id != screen.product_id
                ):
                    raise ApiError(422, "Invalid selected product", "invalid_chat_selection")
            for pid, sid in incoming.shade_selections.items():
                if pid not in products or not any(s.id == sid for s in products[pid].shades):
                    raise ApiError(422, "Invalid selected shade", "invalid_chat_selection")
                if pid in context.candidate_ids:
                    context.shade_selections[pid] = sid
        if (
            select_screen
            and screen
            and screen.screen_id in ("product-detail", *COMPARISON_SCREENS)
            and screen.product_id
        ):
            context.selected_product_id = screen.product_id
            if screen.shade_id:
                context.shade_selections[screen.product_id] = screen.shade_id
            else:
                context.shade_selections.pop(screen.product_id, None)
        return context

    async def _answer_session(
        self, incoming: ChatRequest, owner: str | None, *, consider_compound=False
    ):
        loaded = await load_session_scope(
            incoming,
            owner,
            self._sessions,
            consider_compound=consider_compound,
            owner_access=legacy_owner_access,
        )
        if loaded.replayed is not None:
            return loaded.replayed
        repo = self._sessions
        state, ref = loaded.state, loaded.ref
        request_id, fingerprint = loaded.request_id, loaded.fingerprint
        conversation_id, load_error = loaded.conversation_id, loaded.load_error
        req = incoming.model_copy(deep=True)
        # The execution receipt belongs to the whole server request, not this copied input.
        req._g7_execution = incoming._g7_execution
        g2_enabled = req.locale == "ko" and get_settings().g1_supervisor_enabled
        general_only = g2_enabled and req.general_makeup
        old_pending = state.pending_clarification if state and g2_enabled else None
        if (
            g2_enabled
            and incoming.clarification_id
            and (not old_pending or incoming.clarification_id != old_pending.id)
        ):
            raise ApiError(409, "Clarification changed", "chat_clarification_conflict")
        focus_changed = bool(
            old_pending
            and (
                (
                    incoming.screen_context
                    and incoming.screen_context.product_id
                    and incoming.screen_context.product_id != old_pending.product_id
                    and not incoming.clarification_id
                )
                or (
                    incoming.chat_context
                    and incoming.chat_context.selected_product_id
                    and incoming.chat_context.selected_product_id != old_pending.product_id
                    and (
                        not incoming.clarification_id
                        or incoming.chat_context.selected_product_id
                        != state.context.selected_product_id
                    )
                )
                or (
                    not incoming.clarification_id
                    and incoming.chat_context
                    and incoming.chat_context.shade_selections != state.context.shade_selections
                )
            )
        )
        active_pending = old_pending if incoming.clarification_id and not focus_changed else None
        resolved_target = active_pending.product_id if active_pending else None
        cancelled = bool(old_pending and _cancels_pending(req.message))
        goal_changed = bool(old_pending and abandons_ingredient_goal(req))
        if general_only:
            req.screen_context = None
            req.style_context = None
        # Client candidate lists/filters are never promoted into a server-owned snapshot.
        req.chat_context = state.context.model_copy(deep=True) if state else None
        if state is not None:
            req._previous_displayed_product_ids = tuple(
                item["id"]
                for item in state.last_response.get("products", [])
                if isinstance(item, dict) and item.get("id") in state.context.candidate_ids
            )
        if req._native_product_read is not None:
            requirement = req._native_product_read.product_requirement
            req._product_requirement = requirement.model_copy(deep=True) if requirement else None
            req._product_contract_required = bool(
                requirement and (requirement.kind or requirement.name_term)
            )
        if resolved_target:
            req.chat_context.selected_product_id = resolved_target
            if req.screen_context and req.screen_context.product_id != resolved_target:
                req.screen_context = None  # Same question ID: old screen is not a new selection.
        if focus_changed and general_only:
            try:
                await self._validate_session_context(req.chat_context, incoming.chat_context, None)
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
        context = resolve_context(req)
        if state:
            context.state_source = "server_session"
            context.session_version = state.state_version
            context.result_set_id = str(state.result_set_id)
        decision = route_intent(context)
        if self._ab_reads is not None and not (cancelled or general_only or goal_changed):
            response = await self._try_ab_read(req, owner, "session", pending=active_pending)
            if response is not None:
                next_pending = old_pending
                if (
                    active_pending
                    and response.ingredient_results
                    and all(item.verified for item in response.ingredient_results)
                ):
                    next_pending = None
                response.pending_clarification = next_pending
                if incoming._g7_execution is not None or response.chat_context is None:
                    return response
                current = response.chat_context
                renewed = state is None or (
                    current.candidate_ids != state.context.candidate_ids
                    or current.shade_selections != state.context.shade_selections
                )
                return await self._store_session_reply(
                    req,
                    owner,
                    repo,
                    state,
                    ref,
                    response,
                    request_id,
                    fingerprint,
                    conversation_id,
                    next_pending=next_pending,
                    renewed=renewed,
                )
        if consider_compound and not (old_pending or general_only or req.screen_context):
            previous = incoming._compound_context
            if incoming._g7_execution is None and state:
                previous = state.context.compound
            response = await self._try_compound(
                req,
                context,
                decision,
                previous,
                product_context=state.context if state and previous is None else None,
            )
            if response is not None:
                if incoming._g7_execution is not None:
                    # G7 owns the completed response and restores exact options without Redis.
                    return response
                return await self._store_session_reply(
                    req,
                    owner,
                    repo,
                    state,
                    ref,
                    response,
                    request_id,
                    fingerprint,
                    conversation_id,
                    next_pending=None,
                    renewed=True,
                )
            if not ref and incoming.request_type == "chat":
                original_context = resolve_context(incoming)
                return await self._answer_single(
                    incoming, owner, original_context, route_intent(original_context), False
                )
        if general_only:
            decision.intent = "general"
        if decision.intent == "compound":
            return await self._run_supervisor(req, context, decision)
        model_turn = (
            await self._choose_g1_turn(req)
            if ref is None
            and not general_only
            and not cancelled
            and not req.recent_messages
            and not (
                g2_enabled and _G2_FILTER.search(req.message) and _FILTER_CHANGE.search(req.message)
            )
            and incoming.chat_context is None
            and req.style_context is None
            and decision.intent in {"general", "product", "ingredient"}
            else None
        )
        registered_plan = None
        if (
            active_pending
            and active_pending.missing_slot == "shade"
            and active_pending.product_id
            and not (general_only or cancelled or goal_changed)
        ):
            try:
                product = await self._catalog.get_product(active_pending.product_id)
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
            if product and product.id == active_pending.product_id:
                # An exact Catalog option answer must not become a new LLM product search.
                matches = [
                    s for s in product.shades if _shade_label(s.name) == _shade_label(req.message)
                ]
                if matches:
                    registered_plan = (
                        SearchPlan(intent="detail", scope="previous", shade_name=matches[0].name)
                        if len(matches) == 1
                        else SearchPlan(intent="general")
                    )
        decision.slots = (
            SearchPlan(intent="general")
            if general_only or cancelled
            else registered_plan
            if registered_plan is not None
            else model_turn.plan
            if model_turn
            else await self._interpret_beauty(req, pending=active_pending)
        )
        slots = decision.slots
        if (
            state is not None
            and slots.intent == "detail"
            and slots.scope == "previous"
            and slots.selection == "recommendation_reason"
            and not (active_pending or general_only or cancelled or goal_changed)
        ):
            previous_response = ChatResponse.model_validate(state.last_response)
            visible = [
                product
                for product in previous_response.products
                if product.id in req._previous_displayed_product_ids
            ]
            try:
                await self._validate_session_context(
                    state.context.model_copy(deep=True), incoming.chat_context, None
                )
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
            visible_ids = {product.id for product in visible}
            option_search = previous_response.option_search
            if option_search is not None:
                items = [
                    item
                    for item in option_search.items
                    if item.product_id in visible_ids and item.group != "EXCLUDED"
                ]
                option_search = (
                    option_search.model_copy(
                        update={
                            "items": items,
                            "products": [p for p in option_search.products if p.id in visible_ids],
                        }
                    )
                    if items
                    else None
                )
            has_checks = bool(
                option_search
                and any(
                    check.condition != "identity"
                    for item in option_search.items
                    for check in item.checks
                )
            )

            async def read_catalog(method, *args):
                return await getattr(self._catalog, method)(*args)

            try:
                reason_rows = (
                    await validated_skincare_reason_rows(
                        state.native_product_read, state.context, read_catalog
                    )
                    if incoming._g7_execution is None
                    else []
                )
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
            answer = {
                "ko": "앞서 확인했던 조건과 미확인 사항을 제품 카드에 표시했어요. "
                "확인 당시의 기록이며 모든 추천 이유가 기록된 것은 아니에요."
                if has_checks
                else "이전 추천 근거를 확인할 수 없어요. 조건을 다시 알려 주시면 확인할게요.",
                "en": "The cards show the conditions checked at the time and any unknowns; "
                "they may not include every recommendation reason."
                if has_checks
                else "The previous recommendation evidence is unavailable. "
                "Tell me the conditions to check again.",
                "ja": "カードに当時確認した条件と未確認事項を表示しました。"
                "すべての推薦理由が記録されているわけではありません。"
                if has_checks
                else "以前の推薦根拠を確認できません。条件を教えてください。",
                "zh": "卡片显示了当时确认的条件及未确认事项，不一定包含全部推荐理由。"
                if has_checks
                else "无法确认之前的推荐依据，请告知条件以便重新查询。",
            }[req.locale]
            answer = skincare_reason_answer(reason_rows, req.locale) or answer
            response = ChatResponse(
                answer=answer,
                products=visible,
                option_search=option_search,
                chat_context=state.context.model_copy(deep=True),
                result_type="product_detail",
            )
            response._native_product_read = state.native_product_read
            if incoming._g7_execution is not None:
                return response
            return await self._store_session_reply(
                req,
                owner,
                repo,
                state,
                ref,
                response,
                request_id,
                fingerprint,
                conversation_id,
                next_pending=old_pending,
                renewed=False,
            )
        if (
            g2_enabled
            and state
            and ref
            and not old_pending
            and slots.shade_reference == "alternate"
            and slots.intent == "detail"
            and slots.scope == "previous"
            and not (
                slots.shade_name
                or slots.query
                or slots.ordinal
                or slots.selection
                or slots.compare_ordinals
                or slots.comparison_names
                or slots.ingredient_conditions
                or slots.ingredient_name
                or slots.unsupported_conditions
                or direct_comparison(req, slots)
            )
        ):
            selected = state.context.selected_product_id
            previous_shade = state.context.shade_selections.get(selected) if selected else None
            same_focus = (
                selected
                and selected in state.context.candidate_ids
                and incoming.chat_context.selected_product_id in (None, selected)
                and incoming.chat_context.shade_selections.get(selected) in (None, previous_shade)
                and (
                    req.screen_context is None
                    or (
                        req.screen_context.product_id in (None, selected)
                        and req.screen_context.shade_id in (None, previous_shade)
                    )
                )
            )
            conditions = (
                _previous_ingredient_conditions(state, selected, previous_shade)
                if same_focus and previous_shade
                else []
            )
            try:
                product = await self._catalog.get_product(selected) if conditions else None
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
            choices = (
                [shade for shade in product.shades if shade.id != previous_shade]
                if product
                and product.id == selected
                and any(shade.id == previous_shade for shade in product.shades)
                else []
            )
            if len(choices) == 1:
                req.chat_context.selected_option_id = None
                req.screen_context = ScreenContext(
                    screen_id="product-detail", product_id=selected, shade_id=choices[0].id
                )
                slots.ingredient_lookup = True
                slots.ingredient_conditions = [
                    IngredientPlanCondition(ingredient_name=c.ingredient_name, operator=c.operator)
                    for c in conditions
                ]
                decision.intent = "ingredient"
            else:
                if not choices:
                    return ChatResponse(
                        answer="성분을 다시 확인할 상품과 호수를 알려 주세요.",
                        products=[],
                        chat_context=state.context.model_copy(update={"session": ref}),
                        result_type="clarification",
                        session_status="unchanged",
                    )
                question = PendingClarification(
                    id=uuid4(),
                    missing_slot="shade",
                    product_id=selected,
                    result_set_id=state.result_set_id,
                    created_request_id=request_id,
                    created_state_version=state.state_version + 1,
                    expires_at=state.expires_at,
                    ingredient_conditions=conditions,
                )
                reply = ChatResponse(
                    answer="확인할 다른 호수를 골라 주세요. "
                    + ", ".join(s.name for s in choices[:6]),
                    products=[],
                    chat_context=state.context.model_copy(deep=True),
                    result_type="clarification",
                    pending_clarification=question,
                )
                return await self._store_session_reply(
                    req,
                    owner,
                    repo,
                    state,
                    ref,
                    reply,
                    request_id,
                    fingerprint,
                    conversation_id,
                    next_pending=question,
                    renewed=False,
                )
        if (
            req.recent_messages
            and ref is None
            and incoming.chat_context is None
            and not general_only
            and req.style_context is None
            and slots.intent == "search"
            and slots.scope == "catalog"
            and not slots.ordinal
            and not slots.selection
            and not slots.compare_ordinals
            and not (_G2_FILTER.search(req.message) and _FILTER_CHANGE.search(req.message))
        ):
            # History helps classify the turn; an independent search still uses G1 tools.
            model_turn = await self._choose_g1_turn(req)
            if model_turn:
                slots = decision.slots = model_turn.plan
        if (
            active_pending
            and active_pending.product_id
            and slots.intent in {"detail", "price"}
            and (slots.ordinal is not None or slots.query is not None)
        ):
            target = await _resolve_product_reference(req.chat_context, slots, self._catalog)
            if target and target != active_pending.product_id:
                focus_changed = True
                resolved_target = target
                req.chat_context.selected_product_id = target
                req.screen_context = None
                active_pending = None
        if goal_changed:
            active_pending = None
        if active_pending and slots.intent == "detail" and not cancelled and not general_only:
            slots.ingredient_lookup = True
            if not slots.ingredient_name and not slots.ingredient_conditions:
                slots.ingredient_conditions = [
                    IngredientPlanCondition(ingredient_name=c.ingredient_name, operator=c.operator)
                    for c in active_pending.ingredient_conditions
                ]
        pending_ambiguous = False
        if cancelled:
            model_turn = G1ModelTurn(slots, answer="성분 확인 질문을 취소했어요.")
        elif (
            active_pending
            and slots.intent == "general"
            and not general_only
            and (
                registered_plan is not None or not re.search(r"설명|방법|어떻게|알려", req.message)
            )
        ):
            pending_ambiguous = True
            model_turn = G1ModelTurn(
                slots,
                answer=(
                    "확인할 상품을 선택해 주세요."
                    if active_pending.missing_slot == "product"
                    else "확인할 상품의 호수를 선택해 주세요."
                ),
            )
        # Normalize a stated budget before rejecting an otherwise representable refinement.
        diagnostic_before = _plan_diagnostic_snapshot(req, slots)
        _normalize_previous_budget(req.message, slots, has_previous=state is not None)
        _normalize_previous_product_count(
            req.message,
            slots,
            can_limit=bool(
                state
                and state.native_product_read
                and state.native_product_read.operation == "recommend_profile"
                and state.context.filters.option_search
                and slots.intent == "refine"
                and slots.scope == "previous"
            ),
        )
        unsupported = g2_enabled and not general_only and _unsupported_g2_change(req.message, slots)
        rejected = bool(unsupported and not can_check_prior_moisturizing(req, slots))
        _log_plan_rejection_diagnostic(req, diagnostic_before, slots, rejected=rejected)
        if rejected:
            slots = decision.slots = SearchPlan(intent="general")
            model_turn = G1ModelTurn(
                slots,
                answer=(
                    "요청한 조건 중 현재 확인하거나 적용할 수 없는 조건이 있어 변경하지 않았어요. "
                    "상품에 등록된 매트 제형이나 가격 조건으로 "
                    "바꾸거나, 적용할 조건을 구체적으로 알려 주세요."
                ),
            )
        if (
            (state or general_only)
            and model_turn is None
            and slots.intent == "general"
            and req.locale == "ko"
            and get_settings().g1_supervisor_enabled
        ):
            # General interludes do not retrieve unrequested products from the legacy graph.
            try:
                answer = await self._llm.complete(build_messages(req, []))
            except UpstreamError as exc:
                raise ApiError(502, "Chatbot is temporarily unavailable", "upstream_error") from exc
            if not isinstance(answer, str) or not answer.strip():
                raise ApiError(502, "Invalid general answer", "invalid_tool_result")
            model_turn = G1ModelTurn(slots, answer=answer.strip())
        if (
            g2_enabled
            and slots.intent in {"search", "refine"}
            and refers_to_same_budget(req.message)
        ):
            if state:
                slots.intent = "refine"
            elif ref is None and not load_error:
                slots.intent = "search"
                slots.scope = "catalog"
        comparing = direct_comparison(req, slots)
        restored_price = (
            state is None
            and ref is None
            and load_error is None
            and not comparing
            and _restored_price_ordinal(req, slots)
        )
        if restored_price:
            # Historical order identifies the referenced card. Catalog verifies the products anew.
            req.chat_context = BeautyContext(
                issued_at=int(time.time()),
                filters=BeautyFilters(),
                candidate_ids=list(req._historical_product_ids),
            )
            try:
                await self._validate_session_context(req.chat_context, None, None)
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
            except ApiError as exc:
                if exc.code == "chat_catalog_changed":
                    raise ApiError(
                        409, "Historical candidates changed; search again", "chat_session_required"
                    ) from exc
                raise
            slots = decision.slots = SearchPlan(
                intent="price", scope="previous", ordinal=slots.ordinal
            )
        independent = (
            slots.intent == "general"
            or (comparing and req.screen_context and req.screen_context.product_id)
            or (
                slots.intent == "search"
                and slots.scope == "catalog"
                and not slots.ordinal
                and not slots.compare_ordinals
                and not slots.selection
            )
            or (
                slots.intent in {"detail", "price"}
                and req.screen_context
                and req.screen_context.product_id
                and (slots.intent == "detail" or req.screen_context.screen_id == "product-detail")
                and not slots.ordinal
                and not slots.compare_ordinals
                and not slots.selection
            )
        )
        if req._native_product_read is not None and slots.intent in {"search", "refine"}:
            if slots.intent == "search" and independent:
                req._native_product_read = None
                req._product_requirement = None
                req._product_contract_required = False
            else:
                requirement = req._native_product_read.product_requirement
                req._product_requirement = (
                    requirement.model_copy(deep=True) if requirement else None
                )
                req._product_contract_required = bool(
                    requirement and (requirement.kind or requirement.name_term)
                )
                if req._product_contract_required and slots.product_requirement is None:
                    from app.schemas.consultation_task import ProductRequirementChange

                    # A missing delta retains the validated server input, never a guessed type.
                    slots.product_requirement = ProductRequirementChange(operation="keep")
        if (
            g2_enabled
            and not state
            and ref is None
            and slots.intent == "detail"
            and (slots.ingredient_lookup or slots.ingredient_name or slots.ingredient_conditions)
            and not (req.screen_context and req.screen_context.product_id)
        ):
            return ChatResponse(
                answer="성분을 확인할 상품과 호수를 선택해 주세요.",
                products=[],
                result_type="clarification",
            )
        if not state and not independent and not restored_price:
            if load_error:
                raise load_error
            if repo.client is None:
                raise ApiError(503, "Chat session storage unavailable", "chat_session_unavailable")
            raise ApiError(
                409, "A server result set is required; search again", "chat_session_required"
            )
        if (
            not state
            and req.screen_context
            and (req.screen_context.screen_id == "product-detail" or comparing)
            and independent
            and slots.intent in {"detail", "price"}
            # The G1 detail tool validates product and shade before selecting them.
            # Let it return a clarification for a mismatched screen shade.
            and not (model_turn and model_turn.tool_name == DETAIL_TOOL)
        ):
            req.chat_context = await self._validate_session_context(
                BeautyContext(issued_at=int(time.time()), filters=BeautyFilters()),
                None,
                req.screen_context,
                select_screen=True,
            )
        elif slots.intent == "search" and independent:
            # Reset stale Catalog references, but retain server-owned ingredient constraints.
            req.chat_context = (
                BeautyContext(
                    issued_at=int(time.time()),
                    filters=BeautyFilters(
                        ingredient_conditions=state.context.filters.model_copy(
                            deep=True
                        ).ingredient_conditions
                    ),
                )
                if state
                else None
            )
            req.screen_context = None
        elif state and slots.intent != "general":
            if (
                req.screen_context
                and req.screen_context.screen_id not in ("product-detail", *COMPARISON_SCREENS)
                and req.screen_context.product_id in req.chat_context.candidate_ids
                and incoming.chat_context.selected_product_id
                and incoming.chat_context.selected_product_id != req.screen_context.product_id
            ):
                req.screen_context = None
            try:
                await self._validate_session_context(
                    req.chat_context,
                    incoming.chat_context.model_copy(
                        update={"selected_product_id": resolved_target}
                    )
                    if resolved_target
                    else incoming.chat_context,
                    req.screen_context,
                    select_screen=(
                        bool(
                            not req.chat_context.selected_product_id
                            and not incoming.chat_context.selected_product_id
                            and req.screen_context
                            and req.screen_context.product_id in req.chat_context.candidate_ids
                        )
                        if comparing
                        else not slots.ordinal
                        and not slots.compare_ordinals
                        and not slots.selection
                    ),
                )
            except UpstreamError as exc:
                raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
        context = resolve_context(req)
        if state:
            context.state_source = "server_session"
            context.session_version = state.state_version
            context.result_set_id = str(state.result_set_id)
        response = await self._run_supervisor(
            req,
            context,
            decision,
            thread_id=ref.session_id if state and ref else None,
            request_id=request_id,
            model_turn=model_turn,
        )
        if (
            state is not None
            and incoming._g7_execution is None
            and slots.selection == "option_usage"
            and response.products
            and response.option_search is not None
            and response.supervisor.result.status in {"success", "partial"}
        ):
            try:
                explanation = await explain_general_question(req, self._llm, option_followup=True)
            except ApiError:
                # Preserve the already validated catalog response and session on model failure.
                pass
            else:
                response.answer = f"{explanation}\n\n{response.answer}"
        if (
            state is not None
            and not state.last_response.get("products")
            and req._server_history
            and slots.intent == "search"
            and slots.scope == "catalog"
            and slots.query
            and slots.query.casefold() not in req.message.casefold()
            and slots.query.casefold() in state.last_response.get("answer", "").casefold()
            and any(
                turn.role == "assistant" and turn.text == state.last_response.get("answer")
                for turn in req.recent_messages
            )
            and response.products
        ):
            # A fresh name search identifies products; it does not prove prior free-text conditions.
            response.answer = {
                "ko": "상품을 다시 검색했어요. 앞선 조건의 충족 여부는 "
                "이 검색 결과만으로 확정할 수 없어요.",
                "en": "These products were searched again. The earlier conditions "
                "are not verified by this search alone.",
                "ja": "商品を再検索しました。以前の条件を満たすかは、"
                "この検索結果だけでは確認できません。",
                "zh": "已重新搜索产品，仅凭本次搜索结果无法确认是否满足之前的条件。",
            }[req.locale]
        if req._native_product_read is not None and response._native_product_read is None:
            continuation = req._native_product_read.model_copy(deep=True)
            if response._product_assessment and response._product_assessment.status == "completed":
                continuation.product_requirement = response._product_assessment.requirement
            response._native_product_read = continuation
        if restored_price:
            # A historical card lookup does not create a new search capability.
            response.chat_context = None
            return response
        result = response.supervisor.result
        if unsupported or pending_ambiguous:
            response.result_type = "clarification"
        ctx = response.chat_context
        if (
            ctx
            and req.chat_context
            and slots.intent in {"detail", "price"}
            and ctx.candidate_ids == req.chat_context.candidate_ids
            and ctx.filters.option_search
        ):
            ctx.option_scope = req.chat_context.option_scope
        next_pending = old_pending
        pending_changed = False
        if g2_enabled and state:
            errors = result.status == "error" or any(
                r.status == "error" or r.verdict == "ERROR"
                for r in response.ingredient_results or []
            )
            if not errors:
                if (
                    cancelled
                    or goal_changed
                    or focus_changed
                    or slots.intent in {"search", "refine"}
                ):
                    next_pending = None
                ingredient_detail = slots.intent == "detail" and (
                    slots.ingredient_lookup or slots.ingredient_name or slots.ingredient_conditions
                )
                if ingredient_detail:
                    missing = next(
                        (
                            r
                            for r in response.ingredient_results or []
                            if r.reason == "shade_required"
                        ),
                        None,
                    )
                    missing_product = bool(
                        ctx and not ctx.selected_product_id and not response.products
                    )
                    if missing or missing_product:
                        conditions = [
                            IngredientFilter.model_validate(c.model_dump())
                            for c in slots.ingredient_conditions
                        ]
                        if slots.ingredient_name:
                            conditions.append(
                                IngredientFilter(
                                    ingredient_name=slots.ingredient_name,
                                    operator=slots.ingredient_operator,
                                )
                            )
                        # Deduplicate the same condition before enforcing the existing limit.
                        conditions = list(
                            {(c.ingredient_name, c.operator): c for c in conditions}.values()
                        )
                        if len(conditions) > 6:
                            raise ApiError(400, "Too many ingredient conditions", "invalid_request")
                        slot = "shade" if missing else "product"
                        pid = missing.product_id if missing else None
                        if (
                            old_pending
                            and old_pending.missing_slot == slot
                            and old_pending.product_id == pid
                            and old_pending.ingredient_conditions == conditions
                        ):
                            next_pending = old_pending
                        else:
                            next_pending = PendingClarification(
                                id=uuid4(),
                                missing_slot=slot,
                                product_id=pid,
                                result_set_id=state.result_set_id,
                                created_request_id=request_id,
                                created_state_version=state.state_version + 1,
                                expires_at=state.expires_at,
                                ingredient_conditions=conditions,
                            )
                    elif response.ingredient_results:
                        next_pending = None
                pending_changed = next_pending != old_pending
            response.pending_clarification = next_pending
            if next_pending and response.result_type == "clarification" and not pending_changed:
                response.chat_context = state.context.model_copy(deep=True, update={"session": ref})
                response.session_status = "unchanged"
                return response
            if pending_changed and (ctx is None or next_pending):
                source = req.chat_context if focus_changed and general_only else state.context
                ctx = response.chat_context = source.model_copy(deep=True)
        if (
            state
            and ctx is None
            and not pending_changed
            and slots.intent == "general"
            and incoming.locale == "ko"
            and get_settings().g1_supervisor_enabled
        ):
            # An intervening explanation must not discard the previous result set.
            response.chat_context = state.context.model_copy(deep=True, update={"session": ref})
            response.session_status = "unchanged"
            return response
        if state and comparing and req.screen_context and req.screen_context.ingredient_comparison:
            response.chat_context = state.context.model_copy(deep=True, update={"session": ref})
            response.session_status = "unchanged"
            return response
        partial_ingredients = bool(response.products) and any(
            r.product_id in {p.id for p in response.products}
            and r.status != "error"
            and r.verdict != "ERROR"
            for r in response.ingredient_results or []
        )
        # An explicit detail filter change belongs to the existing search session
        # even if one ingredient lookup fails. Keep failed searches and unrelated
        # tool errors on their existing no-commit path.
        persist_failed_detail = bool(
            state
            and ctx
            and response.products
            and result.tool == "beauty"
            and slots.intent == "detail"
            and slots.persist_ingredient_conditions
            and (slots.ingredient_name or slots.ingredient_conditions)
            and ctx.candidate_ids == state.context.candidate_ids
            and ctx.scope_ids == state.context.scope_ids
            and all(p.id in state.context.candidate_ids for p in response.products)
        )
        if not pending_changed and (
            not ctx
            or result.status == "unsupported"
            or (result.status == "error" and not partial_ingredients and not persist_failed_detail)
            or (response.result_type == "clarification" and not response.products)
        ):
            if state and ctx:
                if not response.products:
                    response.chat_context = state.context.model_copy(deep=True)
                same_result_set = (
                    response.chat_context.option_scope == state.context.option_scope
                    and response.chat_context.candidate_ids == state.context.candidate_ids
                    and response.chat_context.scope_ids == state.context.scope_ids
                    and response.chat_context.filters == state.context.filters
                    # Positive selection hints replay on retry; None cannot clear a saved selection.
                    and (
                        response.chat_context.selected_product_id is not None
                        or state.context.selected_product_id is None
                    )
                )
                if same_result_set:
                    response.chat_context.session = ref
                    response.session_status = "unchanged"
                else:
                    # A failed replacement must never label new cards with the old capability.
                    response.chat_context.session = None
                    response.session_status = "unavailable"
                    response.answer += "\n" + TEXT[req.locale]["session_unavailable"]
            elif ctx and response.products and result.status == "error":
                ctx.session = None
                response.session_status = "unavailable"
                response.answer += "\n" + TEXT[req.locale]["session_unavailable"]
            return response
        try:
            await self._validate_session_context(ctx, None, None)
        except UpstreamError as exc:
            raise ApiError(502, "Catalog validation failed", "upstream_error") from exc
        renewed = state is None or (
            slots.intent in {"search", "refine"}
            or ctx.candidate_ids != state.context.candidate_ids
            or ctx.filters != state.context.filters
            or ctx.option_scope != state.context.option_scope
        )
        return await self._store_session_reply(
            req,
            owner,
            repo,
            state,
            ref,
            response,
            request_id,
            fingerprint,
            conversation_id,
            next_pending=next_pending,
            renewed=renewed,
        )

    async def _store_session_reply(
        self,
        req,
        owner,
        repo,
        state,
        ref,
        response,
        request_id,
        fingerprint,
        conversation_id,
        *,
        next_pending,
        renewed,
    ):
        return await store_session_reply(
            req,
            owner,
            repo,
            state,
            ref,
            response,
            request_id,
            fingerprint,
            conversation_id,
            next_pending=next_pending,
            renewed=renewed,
            owner_access=legacy_owner_access,
        )

    async def execute_tool(
        self,
        req: ChatRequest,
        decision: IntentDecision,
        plan: TaskPlan,
        *,
        ar_owner: str | None = None,
    ) -> tuple[ChatResponse, ToolResult]:
        if not plan.tasks or len(plan.tasks) > 1:
            if plan.stop_reason == "compound_request_unsupported":
                replies = {
                    "ko": {
                        "ar": (
                            "AR은 뷰티미러에서 상품과 호수를 확인한 뒤 적용해 주세요. "
                            "지금 얼굴에 적용한 상태는 아니에요."
                        ),
                        "memory": (
                            "기억에는 어떤 내용을 저장할지 먼저 확인할게요. 아직 저장하지 않았어요."
                        ),
                        "other": (
                            "실제 변경은 해당 화면에서 내용을 확인한 뒤 진행해 주세요. "
                            "여기서 실행하지는 않았어요."
                        ),
                    },
                    "en": {
                        "ar": (
                            "Confirm the product and shade in Beauty Mirror before applying AR. "
                            "Nothing has been applied to your face here."
                        ),
                        "memory": (
                            "First, please clarify what you want remembered. "
                            "Nothing has been saved yet."
                        ),
                        "other": (
                            "Confirm the action in its screen before proceeding. "
                            "Nothing has been changed here."
                        ),
                    },
                    "ja": {
                        "ar": (
                            "ビューティーミラーで商品と色番を確認してからARを適用してください。"
                            "ここでは顔に適用していません。"
                        ),
                        "memory": "記憶に保存する内容を先に確認します。まだ保存していません。",
                        "other": (
                            "該当画面で内容を確認してから実行してください。"
                            "ここでは変更していません。"
                        ),
                    },
                    "zh": {
                        "ar": "请先在美妆镜确认商品和色号再应用AR。此处尚未应用到脸部。",
                        "memory": "请先确认希望记住的内容，目前尚未保存。",
                        "other": "请先在对应页面确认操作内容，此处尚未执行更改。",
                    },
                }[req.locale]
                sections = []
                if compound_graph.EXECUTION_REQUEST.search(req.message):
                    sections.append(replies["ar"])
                if re.search(
                    r"기억|저장|삭제|memory|remember|save|記憶|保存|记忆", req.message, re.I
                ):
                    sections.append(replies["memory"])
                return (
                    ChatResponse(
                        answer="\n\n".join(sections or [replies["other"]]),
                        products=[],
                        style_status=(
                            "unsupported" if req.request_type == "style_consultation" else None
                        ),
                    ),
                    ToolResult(tool="beauty", status="unsupported", reason=plan.stop_reason),
                )
            if req.request_type == "style_consultation":
                return ChatResponse(
                    answer=STYLE_TEXT[req.locale]["unsupported"],
                    products=[],
                    style_status="unsupported",
                ), ToolResult(tool="style", status="unsupported", reason=plan.stop_reason)
            return (
                ChatResponse(answer=TEXT[req.locale]["clarify"], products=[]),
                ToolResult(tool="beauty", status="unsupported", reason=plan.stop_reason),
            )
        tool = plan.tasks[0]
        if tool == "ar_command":
            if req.ar_context and req.ar_context.control:
                if not ar_owner:
                    raise ApiError(
                        503, "AR request storage is unavailable", "ar_requests_unavailable"
                    )
                response = await self._plan_control(req, ar_owner)
            else:
                response = await self._propose_ar(req)
            ar = response.ar_result
            status = {
                "proposed": "success",
                "noop": "success",
                "clarification": "clarification",
                "unsupported": "unsupported",
            }[ar.status]
            proposal = ar.action_proposal
            evidence = (
                [
                    EvidenceRef(
                        product_id=proposal.product_id,
                        shade_id=proposal.shade_id,
                        source="catalog_api",
                        verification="verified",
                    )
                ]
                if proposal and not isinstance(proposal, ArControlProposal)
                else []
            )
            return response, ToolResult(
                tool=tool, status=status, evidence=evidence, reason=ar.reason
            )
        if tool == "beauty":
            response = await execute_beauty(
                req, decision.slots, self._catalog, skincare=self._skincare
            )
            if response is None or response.tool_result is None:
                raise ApiError(502, "Missing catalog result", "invalid_tool_result")
            if (
                req.style_context
                and decision.slots.intent in {"search", "refine"}
                and (look_shopping_category(req.message) or _look_search_followup(req.message))
                and response.products
            ):
                response.answer += (
                    "\n"
                    + {
                        "ko": (
                            "룩의 제목과 상품 카테고리를 참고한 후보예요. "
                            "영상 속 사용 제품이나 색상은 확인되지 않았어요."
                        ),
                        "en": (
                            "These are catalog candidates based on the look title and category."
                            " The products and shades used in the video are unverified."
                        ),
                        "ja": (
                            "ルック名と商品カテゴリを参考にした候補です。"
                            "動画で使われた商品や色番は未確認です。"
                        ),
                        "zh": (
                            "这些是参考妆容标题与商品类别的目录候选。"
                            "视频中使用的产品和色号未经确认。"
                        ),
                    }[req.locale]
                )
            return response, response.tool_result
        if tool == "style":
            return await execute_style(req, self._catalog)
        if tool == "knowledge":
            if not _g5_enabled() or req.locale != "ko":
                return (
                    ChatResponse(answer=TEXT[req.locale]["clarify"], products=[]),
                    ToolResult(tool=tool, status="unsupported", reason="tool_unavailable"),
                )
            prior = _prior_knowledge_context(req)
            if prior:
                consultation = await consult_knowledge(req.message, prior_user_context=prior)
            else:
                consultation = await consult_knowledge(req.message)
            status = consultation.reply.status
            return (
                ChatResponse(answer=consultation.answer, products=[], knowledge=consultation.reply),
                ToolResult(
                    tool=tool,
                    status={
                        "answered": "success",
                        "partial": "partial",
                        "insufficient_evidence": "unsupported",
                        "error": "error",
                    }[status],
                    reason=None if status == "answered" else f"g5_{status}",
                ),
            )
        if tool != "graph_chat":
            raise ApiError(503, "Tool is not implemented", "tool_unavailable")
        graph = self._graph if self._graph is not None else GraphRepository(get_driver())
        products = await graph.find_products(extract_terms(req.message))
        answer = await self._llm.complete(build_messages(req, products))
        refs = [
            ProductRef(id=p.id, brand=p.brand, name=p.name, category=p.category) for p in products
        ]
        return ChatResponse(answer=answer, products=refs), ToolResult(
            tool=tool,
            status="partial",
            product_ids=[p.id for p in products],
            evidence=[
                EvidenceRef(
                    product_id=p.id,
                    source="neo4j",
                    verification="partial",
                    reason="graph_copy_not_canonical_revalidation",
                )
                for p in products
            ],
            reason="dedicated_tool_unavailable"
            if decision.intent in {"style", "ingredient"}
            else "legacy_graph_response",
        )

    async def _propose_ar(self, req: ChatRequest) -> ChatResponse:
        result = await propose_ar_command(req, self._ar_llm)
        proposal = result.ar_result.action_proposal if result.ar_result else None
        if proposal is None:
            return result
        try:
            product = await self._catalog.get_product(proposal.product_id)
        except UpstreamError as exc:
            raise ApiError(502, "Catalog is temporarily unavailable", "upstream_error") from exc
        if (
            product is None
            or product.id != proposal.product_id
            or product.makeup_zone != proposal.zone
            or not any(shade.id == proposal.shade_id for shade in product.shades)
        ):
            raise ApiError(422, "Invalid AR product or shade", "invalid_ar_selection")
        return result

    async def _plan_control(self, req: ChatRequest, owner: str) -> ChatResponse:
        ctx = req.ar_context
        previous = None
        if ctx.session_id and ctx.previous_adjustment_id and self._sessions is not None:
            if req._input_guard_pending is not None:
                snapshot = req._guard_ar_adjustment
            else:
                snapshot = await self._sessions.load_adjustment(
                    owner, ctx.session_id, ctx.previous_adjustment_id
                )
            if snapshot and snapshot.state_version == ctx.state_version:
                previous = snapshot
        return await self._ar_agent.plan(req, previous)

    async def acknowledge_ar(self, principal_key: str, ack: ArAckRequest) -> None:
        if ack.guard_context is not None:
            if (
                self._input_guard is None
                or self._sessions is None
                or not principal_key.startswith(("user:", "guest:"))
            ):
                raise ApiError(503, "Guarded AR storage unavailable", "guard_storage_unavailable")
            owner_id = (
                principal_key.removeprefix("user:") if principal_key.startswith("user:") else None
            )
            async with legacy_owner_access(owner_id):
                await SessionInputGuardRepository(
                    self._sessions.client,
                    self._sessions.ttl_seconds,
                ).acknowledge_ar(principal_key, ack)
            return
        if self._input_guard is not None or get_settings().is_production or self._requests is None:
            raise ApiError(503, "AR request storage is unavailable", "ar_requests_unavailable")
        delta = ack.intensity_change
        if delta is not None:
            proposal = self._requests.issued_proposal(principal_key, ack.request_id, ack.command_id)
            if not ack.validates_intensity_change(proposal):
                raise ApiError(422, "Invalid confirmed adjustment", "invalid_ar_result")
        received_at = self._requests.record_ack(principal_key, ack)
        if delta is not None and self._sessions is not None:
            await self._sessions.save_adjustment(
                principal_key,
                ack.session_id,
                ack.command_id,
                ArAdjustmentSnapshot(**delta.model_dump(), state_version=ack.actual_state_version),
                received_at,
            )


def get_chat_service(
    llm: LlmClient = Depends(get_llm_client),
    ar_llm: LlmClient = Depends(get_ar_llm_client),
    catalog: CatalogClient = Depends(get_catalog_client),
    requests: MemoryArRequestRepository = Depends(get_ar_requests),
    sessions: ChatSessionRepository = Depends(get_chat_sessions),
    input_guard: Annotated[InputGuardGateway | None, Depends(get_input_guard_gateway)] = None,
) -> ChatService:
    skincare = SkincareRecommendationTool(
        SkincareRecommendationClient(get_settings().catalog_api_url)
    )
    unified = None
    settings = get_settings()
    if settings.unified_consultation_enabled:
        runtime = SpecialistRuntime(
            llm=llm,
            catalog=catalog,
            skincare=skincare,
            knowledge=configured_knowledge(settings),
            model_accounting=configured_accounting(settings, llm.model),
            knowledge_accounting=configured_accounting(settings, MODEL, kind="knowledge"),
            embedding_accounting=configured_accounting(settings, EMBEDDING_MODEL, kind="embedding"),
        )
        unified = UnifiedConsultationService(UnifiedRequestPreparation(runtime, settings))
    return ChatService(
        None,
        llm,
        catalog,
        requests,
        sessions,
        ar_llm,
        skincare=skincare,
        unified=unified,
        input_guard=input_guard,
    )
