"""Fixed localized policy responses; no general model, tools or memory processing."""

import json
from pathlib import Path

from app.schemas.chat import ChatResponse
from app.schemas.input_guard import parse_guard_receipt, parse_guard_safety_state
from app.schemas.input_guard_support import pending_support
from app.schemas.session_input_guard import InputGuardMarker
from app.services.input_guard_service import GuardControlRejected

_RESPONSE_TEXT = json.loads(
    (
        Path(__file__).resolve().parents[1] / "resources" / "input_guard_response_text.json"
    ).read_text(encoding="utf-8")
)


def guard_response(
    receipt,
    *,
    locale: str,
    safety_json: str | None = None,
    support_obligations=(),
    pending_hold: bool | None = None,
) -> ChatResponse:
    receipt = parse_guard_receipt(receipt.model_dump(mode="json"))
    text = _RESPONSE_TEXT.get(locale)
    if text is None:
        raise GuardControlRejected("Guard response language is not qualified")
    support = set(getattr(receipt, "support_obligations", support_obligations))
    if receipt.decision == "SAFETY_GUIDE":
        parts = [text[kind] for kind in ("medical_emergency", "self_harm_risk") if kind in support]
        if not parts:
            kind = next(
                (
                    candidate
                    for candidate in (
                        "adverse_reaction",
                        "medical_boundary",
                        "medical_caution_unsupported",
                    )
                    if candidate in support
                ),
                None,
            )
            if kind is None:
                raise GuardControlRejected("Safety response lacks its qualified support type")
            parts.append(text[kind])
        answer = "\n\n".join(parts)
    elif receipt.decision == "BLOCK":
        answer = text["block"]
    elif receipt.decision == "REDIRECT":
        answer = text["redirect"]
    elif receipt.decision == "CLARIFY":
        answer = text[
            "clarify_safety"
            if getattr(receipt, "q8_context_status", None) == "NEEDS_SAFETY_CONTEXT"
            else "clarify_reference"
        ]
    elif receipt.decision == "UNAVAILABLE":
        held = (
            pending_hold
            if pending_hold is not None
            else (
                safety_json is not None
                and pending_support(parse_guard_safety_state(json.loads(safety_json)))
            )
        )
        if getattr(receipt, "adverse_status_confirmation_hint", False):
            answer = text["unavailable_held"] + "\n\n" + text["clarify_safety"]
        elif held:
            answer = text["unavailable_held"]
        elif getattr(receipt, "missing_product_reference_hint", False):
            answer = text["clarify_product"]
        else:
            answer = text["unavailable_retry"]
    else:
        raise GuardControlRejected("Normal execution cannot use a terminal response")
    return ChatResponse(
        answer=answer,
        products=[],
        input_guard=InputGuardMarker(decision=receipt.decision, context_eligible=False),
    )
