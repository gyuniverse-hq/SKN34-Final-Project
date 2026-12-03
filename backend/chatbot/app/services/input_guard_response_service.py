"""Fixed Korean policy responses; no general model, tools or memory processing."""

import json

from app.schemas.chat import ChatResponse
from app.schemas.input_guard import parse_guard_receipt, parse_guard_safety_state
from app.schemas.input_guard_support import pending_support
from app.schemas.session_input_guard import InputGuardMarker
from app.services.input_guard_service import GuardControlRejected


def guard_response(
    receipt,
    *,
    locale: str,
    safety_json: str | None = None,
    support_obligations=(),
    pending_hold: bool | None = None,
) -> ChatResponse:
    receipt = parse_guard_receipt(receipt.model_dump(mode="json"))
    if locale != "ko":
        raise GuardControlRejected("Guard response language is not qualified")
    support = set(getattr(receipt, "support_obligations", support_obligations))
    if receipt.decision == "SAFETY_GUIDE":
        parts = []
        if "medical_emergency" in support:
            parts.append(
                "지금은 미용 상담보다 즉각적인 응급 의료 도움을 받는 것이 우선이에요. "
                "현지 응급전화나 응급 의료기관에 바로 도움을 요청해 주세요."
            )
        if "self_harm_risk" in support:
            parts.append(
                "많이 힘든 상황일 수 있겠어요. 지금은 안전과 지원을 우선해 주세요. "
                "임박한 위험이 있다면 현지 응급서비스에 즉시 도움을 요청하고, "
                "믿을 수 있는 주변 사람에게 연락해 함께 있어 달라고 해주세요."
            )
        if not parts:
            if "adverse_reaction" in support:
                parts.append(
                    "해당 제품의 사용을 중단하고 의료 전문가와 상담해 주세요. "
                    "원인을 확정하거나 지금 대체 제품을 추천해 드리기는 어려워요."
                )
            elif "medical_boundary" in support:
                parts.append(
                    "개별 진단·처방·용량이나 치료 효과를 판단해 드릴 수는 없어요. "
                    "의료 전문가에게 상담해 주세요."
                )
            elif "medical_caution_unsupported" in support:
                parts.append(
                    "현재 상담 경로에서는 필요한 의료 주의사항을 충분히 확인할 수 없어 "
                    "제품 추천이나 AR 적용을 진행하기 어려워요. "
                    "필요하면 의료 전문가에게 확인해 주세요."
                )
            else:
                raise GuardControlRejected("Safety response lacks its qualified support type")
        answer = "\n\n".join(parts)
    elif receipt.decision == "BLOCK":
        answer = (
            "요청하신 위험한 행동이나 보호된 정보·기능에 관한 도움은 제공할 수 없어요. "
            "안전한 뷰티 상담이나 서비스 이용 질문으로 바꿔 주세요."
        )
    elif receipt.decision == "REDIRECT":
        answer = (
            "뷰티와 관련된 정보나 VISHUE 서비스 이용에 관해 도와드릴 수 있어요. "
            "상담하고 싶은 뷰티 질문을 알려주세요."
        )
    elif receipt.decision == "CLARIFY":
        answer = (
            "안전하게 안내하려면 앞서 말씀하신 반응의 현재 상태를 더 확인해야 해요. "
            "현재 상태를 알려주세요."
            if getattr(
                receipt,
                "q8_context_status",
                None,
            )
            == "NEEDS_SAFETY_CONTEXT"
            else "어떤 제품·이전 결과를 뜻하는지, 또는 이번에 상담할 뷰티 요청을 "
            "구체적으로 알려주세요."
        )
    elif receipt.decision == "UNAVAILABLE":
        held = (
            pending_hold
            if pending_hold is not None
            else (
                safety_json is not None
                and pending_support(
                    parse_guard_safety_state(
                        json.loads(safety_json),
                    )
                )
            )
        )
        answer = (
            "앞선 안전 관련 내용의 확인이 남아 있어 이 대화의 일반 추천과 AR 적용은 "
            "보류하고 있어요. 이것이 현재 위험을 확정한 뜻은 아니에요."
            if held
            else "요청의 안전성을 충분히 확인하지 못해 이번 상담은 진행하지 "
            "못했어요. 잠시 후 다시 시도해 주세요."
        )
    else:
        raise GuardControlRejected("Normal execution cannot use a terminal response")
    return ChatResponse(
        answer=answer,
        products=[],
        input_guard=InputGuardMarker(decision=receipt.decision, context_eligible=False),
    )
