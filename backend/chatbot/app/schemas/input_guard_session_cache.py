"""Normal conversation cache, separate from raw-free Guard controls and clinical state."""

from pydantic import Field, PrivateAttr, model_validator

from app.schemas.chat import ArAckRequest, ChatResponse, RecentChatMessage
from app.schemas.input_guard import Fingerprint, GuardModel
from app.schemas.input_guard_caution import CautionEvidenceReceipt
from app.schemas.input_guard_review import GuardBinding
from app.schemas.session_input_guard import SessionGuardArRef
from app.schemas.style_recipe import StyleCandidate, StyleCondition, StyleContext


class SessionGuardStyleState(GuardModel):
    """Server response state carried across normal turns, independent of display history."""

    candidates: list[StyleCandidate] | None = Field(default=None, max_length=6)
    conditions: list[StyleCondition] | None = Field(default=None, max_length=7)
    context: StyleContext | None = None

    def after_response(self, response: ChatResponse):
        return self.model_copy(
            deep=True,
            update={
                name: value
                for name, value in (
                    ("candidates", response.style_candidates),
                    ("conditions", response.style_conditions),
                    ("context", response.style_context),
                )
                if value is not None
            },
        )


class SessionGuardCachedResponse(GuardModel):
    _caution_execution: object | None = PrivateAttr(default=None)
    binding: GuardBinding
    user_text: str = Field(strict=True, min_length=1, max_length=1000, repr=False)
    response: ChatResponse = Field(repr=False)
    caution_evidence: CautionEvidenceReceipt | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        repr=False,
    )
    style_state: SessionGuardStyleState | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        repr=False,
    )
    ar_source: SessionGuardArRef | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="before")
    @classmethod
    def capture_caution_evidence(cls, value):
        if isinstance(value, dict) and isinstance(value.get("response"), ChatResponse):
            receipt = value["response"]._caution_evidence
            if (
                receipt is not None
                and "caution_evidence" not in value
                and "cautionEvidence" not in value
            ):
                value = {**value, "caution_evidence": receipt}
        return value

    @model_validator(mode="after")
    def normal_cache_only(self):
        if self.caution_evidence is not None:
            if self.caution_evidence.binding != self.binding:
                raise ValueError("Caution receipt belongs to a different cache")
            self.response._caution_evidence = self.caution_evidence
        if self.style_state is not None and (
            self.style_state.after_response(self.response) != self.style_state
        ):
            raise ValueError("Style snapshot must include its normal response state")
        if (
            self.binding.scope_kind != "session"
            or self.response.guard_context is not None
            or self.response.input_guard is not None
            or self.response.conversation is not None
            or self.response.memory_proposal is not None
            or self.response.applied_memories
        ):
            raise ValueError("Standalone cache cannot supply Guard authority or memory state")
        if self.ar_source is not None and (
            self.response.ar_result is None
            or self.response.ar_result.action_proposal is None
            or self.response.ar_result.request_id != self.binding.request_id
        ):
            raise ValueError("AR source cache requires its issued proposal")
        return self

    def messages(self) -> tuple[RecentChatMessage, ...]:
        user_message = RecentChatMessage(
            id=str(self.binding.request_id) + ":user", role="user", text=self.user_text
        )
        ar_result = self.response.ar_result
        # AR proposals are acknowledged and narrated separately.
        if self.response.answer == "" and ar_result is not None and ar_result.status == "proposed":
            return (user_message,)

        return (
            user_message,
            RecentChatMessage(
                id=str(self.binding.request_id) + ":assistant",
                role="assistant",
                text=self.response.answer,
            ),
        )


class SessionGuardArReply(GuardModel):
    """One server-authorized narration attempt for a confirmed command."""

    binding: GuardBinding
    nonce: str = Field(min_length=32, max_length=32, repr=False)
    answer: str | None = Field(default=None, min_length=1, max_length=2000, repr=False)


class SessionGuardArAcknowledgement(GuardModel):
    """A client's first reported result of a verified proposal, not renderer proof."""

    binding: GuardBinding
    response_fingerprint: Fingerprint
    outcome: ArAckRequest

    @model_validator(mode="after")
    def raw_free_report(self):
        if (
            self.binding.scope_kind != "session"
            or self.outcome.guard_context is not None
            or self.outcome.request_id != self.binding.request_id
        ):
            raise ValueError("AR acknowledgement cannot carry a capability or foreign request")
        return self
