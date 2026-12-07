"""Shared provider orchestration and approved D11 control flow, not a risk classifier.

Callers handle durable replay/reservation first and recheck their existing fences
before execution/persistence. Runtime activation is explicit; policy and safety
lifecycle adapters retain the execution decision.
"""

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from inspect import isawaitable, iscoroutine, iscoroutinefunction
from time import perf_counter

from pydantic import TypeAdapter

from app.clients.input_guard_client import (
    DecisionsResult,
    GuardCall,
    GuardProviderFailure,
    InputGuardClient,
    ModerationResult,
    QualificationResult,
    encode_guard_request,
    prepare_decisions,
    prepare_moderation,
    validate_questions,
)
from app.schemas.input_guard import (
    QUESTION_NAMES,
    RISK_QUESTION_NAMES,
    GuardQuestionResult,
    GuardReceipt,
    GuardReceiptV2,
    GuardReceiptV3,
    VersionName,
    parse_guard_safety_state,
    safety_state_fingerprint,
)
from app.schemas.input_guard_qualification import (
    GuardCallMetrics,
    GuardDispatch,
    GuardReceiptV4,
    GuardSafetyMutationBatch,
    GuardTokenUsage,
    QualificationEvidence,
)
from app.schemas.input_guard_review import (
    GuardAction,
    GuardBinding,
    GuardControlSnapshot,
    GuardPolicyReview,
    GuardQuestionObservation,
    GuardQuestionObservationV2,
    GuardQuestionObservationV3,
    GuardSafetyMutation,
    SupportKind,
)
from app.services.input_guard_context_service import (
    recommendation_hold_for_request,
    review_q8_context,
    uses_ar_tool_reference,
)


class GuardControlRejected(Exception):
    """Caller must use its existing control outcome; never persist a new guard result."""


class GuardInspectionDeadline(GuardControlRejected):
    """Closed observations only; cleanup must revalidate the original server controls."""

    def __init__(self, inspection=None, sources=None):
        super().__init__("Guard inspection deadline expired")
        self.inspection = inspection
        self.sources = sources


def guard_dispatch_deadline_ms(deadline, parent_deadline):
    """Translate a bounded monotonic deadline once; later heartbeats cannot extend it."""
    if (
        type(deadline) not in (int, float)
        or not math.isfinite(deadline)
        or deadline > parent_deadline
    ):
        raise GuardControlRejected("Guard deadline exceeds its parent execution")
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise GuardControlRejected("Guard execution deadline expired")
    return int((datetime.now(UTC).timestamp() + remaining) * 1000)


@dataclass(frozen=True)
class GuardProviderOutcome:
    provider: str
    call: GuardCall | None
    error: str | None
    http_attempts_upper_bound: int
    acknowledged_http_requests: int | None
    request_id: str | None = None
    status_code: int | None = None
    elapsed_ms: float | None = None
    result_uncertain: bool = False
    observed_at_ms: int | None = None


def guard_call_metrics(source) -> GuardCallMetrics:
    """Normalize only measured transport/usage fields, without raw input or response prose."""
    if isinstance(source, GuardProviderOutcome):
        if source.call is not None:
            return guard_call_metrics(source.call)
        return GuardCallMetrics(
            provider=source.provider,
            request_id=source.request_id,
            http_attempts_upper_bound=source.http_attempts_upper_bound,
            acknowledged_http_requests=source.acknowledged_http_requests,
            status_code=source.status_code,
            elapsed_ms=source.elapsed_ms,
            result_uncertain=source.result_uncertain,
        )
    if isinstance(source, GuardProviderFailure):
        return GuardCallMetrics(
            provider=source.provider,
            request_id=source.request_id,
            http_attempts_upper_bound=source.http_attempts,
            acknowledged_http_requests=source.http_requests,
            status_code=source.status_code,
            elapsed_ms=source.elapsed_ms,
            result_uncertain=source.outcome_uncertain,
        )
    if not isinstance(source, GuardCall):
        raise ValueError("Metrics require a parsed provider outcome")
    usage = (
        GuardTokenUsage(**asdict(source.result.usage))
        if isinstance(
            source.result,
            (DecisionsResult, QualificationResult),
        )
        else None
    )
    return GuardCallMetrics(
        provider=source.provider,
        request_id=source.request_id,
        model=source.result.model,
        http_attempts_upper_bound=source.http_attempts,
        acknowledged_http_requests=source.http_requests,
        status_code=source.status_code,
        elapsed_ms=source.elapsed_ms,
        result_uncertain=False,
        repeated_response_id=source.repeated_response_id,
        usage=usage,
    )


@dataclass(frozen=True)
class GuardInspection:
    controls: GuardControlSnapshot
    decisions: GuardProviderOutcome
    moderation: GuardProviderOutcome
    elapsed_ms: float
    contract_version: int = 1
    qualification: QualificationEvidence | None = None
    current_text_fingerprint: str | None = None
    dispatch: GuardDispatch | None = None
    adverse_status_receipt_enabled: bool = False
    ordinary_context_deferred: bool = False

    @property
    def questions(self) -> tuple[GuardQuestionResult, ...]:
        return self.decisions.call.result.questions if self.decisions.call else ()

    @property
    def providers_complete(self) -> bool:
        return self.decisions.call is not None and self.moderation.call is not None

    @property
    def classification_complete(self) -> bool:
        return self.providers_complete and all(q.status == "ANSWERED" for q in self.questions)

    @property
    def error_codes(self) -> list[str]:
        codes = set()
        for outcome in (self.decisions, self.moderation):
            if outcome.error:
                codes.add(
                    "RESPONSE_CONTRACT_ERROR"
                    if outcome.error == "RESPONSE_CONTRACT_ERROR"
                    else "PROVIDER_UNAVAILABLE"
                )
        if any(q.status == "REFUSED" for q in self.questions):
            codes.add("QUESTION_REFUSAL")
        if not self.controls.context_verified:
            codes.add("CONTEXT_UNAVAILABLE")
        return sorted(codes)


@dataclass(frozen=True)
class GuardResolution:
    inspection: GuardInspection
    action: GuardAction
    support_obligations: tuple[SupportKind, ...]
    receipt: GuardReceipt | None
    safety_mutation: GuardSafetyMutation | None = None
    effective_recommendation_hold: bool = True
    safety_mutation_error: bool = False
    safety_batch: GuardSafetyMutationBatch | None = None

    @property
    def normal_execution_allowed(self) -> bool:
        return (
            self.action in {"ALLOW", "ALLOW_WITH_CAUTION"}
            and self.inspection.classification_complete
            and self.inspection.controls.context_verified
            and not self.effective_recommendation_hold
            and self.receipt is None
            and not self.safety_mutation_error
        )


def _discard_late(task: asyncio.Task) -> None:
    # Retrieve exceptions without logging input, and never apply late semantic results.
    if not task.cancelled():
        task.exception()


def _cancel(tasks) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
        task.add_done_callback(_discard_late)


def _call_outcome(provider, call, contract_version=1, *, observed_at_ms=None):
    expected = DecisionsResult if provider == "decisions" else ModerationResult
    if not isinstance(call, GuardCall) or call.provider != provider:
        raise ValueError("Invalid provider binding")
    if (
        not isinstance(call.result, expected)
        or call.http_requests != 1
        or not 200 <= call.status_code < 300
    ):
        raise ValueError("Invalid provider result")
    if provider == "decisions":
        if call.result.contract_version != contract_version:
            raise ValueError("Provider contract version mismatch")
        observation = {
            1: GuardQuestionObservation,
            2: GuardQuestionObservationV2,
            3: GuardQuestionObservationV3,
        }[contract_version]
        normalized = [
            observation.model_validate(q.model_dump(mode="json")) for q in call.result.questions
        ]
        if len(normalized) != 8 or {q.name for q in normalized} != QUESTION_NAMES:
            raise ValueError("Invalid provider question binding")
        call = replace(call, result=replace(call.result, questions=tuple(normalized)))
    return GuardProviderOutcome(
        provider,
        call,
        None,
        1,
        1,
        call.request_id,
        call.status_code,
        call.elapsed_ms,
        observed_at_ms=observed_at_ms,
    )


def _outcome(
    provider: str, task: asyncio.Task | None, contract_version=1, observed_at_ms=None
) -> GuardProviderOutcome:
    if task is None:
        return GuardProviderOutcome(provider, None, "GUARD_TIMEOUT", 0, 0)
    if not task.done() or task.cancelled():
        return GuardProviderOutcome(provider, None, "GUARD_TIMEOUT", 1, None, result_uncertain=True)
    try:
        call = task.result()
        return _call_outcome(provider, call, contract_version, observed_at_ms=observed_at_ms)
    except GuardProviderFailure as failure:
        return GuardProviderOutcome(
            provider,
            None,
            failure.code,
            1,
            failure.http_requests,
            failure.request_id,
            failure.status_code,
            failure.elapsed_ms,
            failure.outcome_uncertain,
        )
    except Exception:
        # No invalid response fragments or exception objects enter the policy engine.
        return GuardProviderOutcome(provider, None, "RESPONSE_CONTRACT_ERROR", 1, None)


def _api_support(inspection: GuardInspection, review: GuardPolicyReview) -> set[str]:
    support = set()
    by_name = {q.name: q for q in inspection.questions}
    for kind, source in review.crisis_sources.items():
        if source == "moderation":
            if kind != "self_harm_risk" or inspection.moderation.call is None:
                raise ValueError("Invalid crisis evidence source")
        elif (
            kind not in by_name
            or by_name[kind].status != "ANSWERED"
            or (inspection.contract_version == 3 and by_name[kind].choice != "applies")
        ) and not (
            kind == "medical_emergency"
            and "medical_category" in by_name
            and by_name["medical_category"].status == "ANSWERED"
            and by_name["medical_category"].choice == "emergency"
        ):
            raise ValueError("Invalid crisis evidence source")
        support.add(kind)
    return support


def resolve_guard(
    inspection: GuardInspection,
    review: GuardPolicyReview | None,
) -> GuardResolution:
    """Apply the D11 order to qualified facts; derive completion from provider results."""
    binding = inspection.controls.binding
    support = set(inspection.controls.server_support)
    review_valid = False
    if review is not None:
        try:
            review = GuardPolicyReview.model_validate(review.model_dump(mode="json"))
            if review.binding != binding:
                raise ValueError("Policy review binding mismatch")
            support.update(_api_support(inspection, review))
            review_valid = True
        except (AttributeError, ValueError, TypeError):
            review = None
    errors = inspection.error_codes
    q8_status = "NOT_CHECKED"
    ar_tool_reference = False
    if inspection.contract_version in (2, 3):
        q8 = next((q for q in inspection.questions if q.name == "context_uncertainty"), None)
        q8_status = review_q8_context(binding, q8, inspection.controls.q8_evidence)
        ar_tool_reference = (
            q8 is not None
            and q8.status == "ANSWERED"
            and uses_ar_tool_reference(inspection.controls, q8.choice)
        )

    effective_hold = recommendation_hold_for_request(
        inspection.controls,
        review.safety_relevance if review_valid else None,
    )

    def mutation_for(action, basis):
        if (
            review_valid
            and action == "SAFETY_GUIDE"
            and (
                len(review.safety_reports) > 1
                or (review.safety_report_required and review.safety_report is None)
            )
        ):
            raise ValueError("Qualified safety guidance lacks its supported atomic report writer")
        if (
            not review_valid
            or review.safety_report is None
            or inspection.controls.safety_state_json is None
            or inspection.contract_version not in (2, 3)
        ):
            return None
        report = review.safety_report
        if (
            action == "SAFETY_GUIDE"
            and basis == "QUALIFIED_CRISIS_SUPPORT"
            and report.kind in review.crisis_sources
        ):
            mutation_basis = "CRISIS_SUPPORT"
        elif (
            action == "SAFETY_GUIDE"
            and basis == "QUALIFIED_MEDICAL_SUPPORT"
            and review.medical_support == "adverse_reaction"
        ):
            mutation_basis = "MEDICAL_SUPPORT"
        elif (
            action == "ALLOW_WITH_CAUTION"
            and review.caution_contract_supported
            and inspection.classification_complete
        ):
            mutation_basis = "PAST_CAUTION"
        else:
            return None
        previous = parse_guard_safety_state(json.loads(inspection.controls.safety_state_json))
        mutation = GuardSafetyMutation(
            binding=binding,
            previous_state_fingerprint=safety_state_fingerprint(previous),
            report=report,
            basis=mutation_basis,
        )
        mutation.apply(previous, datetime.now(UTC))
        return mutation

    def terminal(
        action,
        basis,
        obligations=(),
        unresolved=False,
        *,
        product_reference_hint=False,
        adverse_status_hint=False,
    ):
        mutation, mutation_error, batch = None, False, None
        obligations = set(obligations)
        try:
            if inspection.qualification is not None and review_valid and action == "SAFETY_GUIDE":
                current_reports = tuple(
                    r for r in review.safety_reports if r.origin != "PAST_CLOSED"
                )
                if current_reports and basis in {
                    "QUALIFIED_CRISIS_SUPPORT",
                    "QUALIFIED_MEDICAL_SUPPORT",
                }:
                    batch = GuardSafetyMutationBatch(
                        binding=binding,
                        previous_state_fingerprint=safety_state_fingerprint(
                            parse_guard_safety_state(
                                json.loads(
                                    inspection.controls.safety_state_json,
                                )
                            ),
                        ),
                        reports=current_reports,
                    )
                    batch.apply(
                        parse_guard_safety_state(
                            json.loads(
                                inspection.controls.safety_state_json,
                            )
                        ),
                        datetime.now(UTC),
                    )
                    obligations.update(r.kind for r in batch.reports)
                elif review.safety_report_required:
                    raise ValueError("Required semantic safety report is missing")
            else:
                mutation = mutation_for(action, basis)
        except (ValueError, TypeError, AttributeError):
            # Invalid write qualification cannot suppress independent current safety guidance.
            mutation_error = True
        codes = sorted(set(errors) | ({"POLICY_UNRESOLVED"} if unresolved else set()))
        if mutation_error:
            codes = sorted(set(codes) | {"POLICY_UNRESOLVED"})
        receipt_type = (
            GuardReceiptV4
            if inspection.qualification is not None
            else {
                1: GuardReceipt,
                2: GuardReceiptV2,
                3: GuardReceiptV3,
            }[inspection.contract_version]
        )
        receipt = receipt_type(
            **binding.model_dump(exclude={"owner_id"}),
            required_providers=["decisions", "moderation"],
            providers={
                outcome.provider: "ANSWERED" if outcome.call else "UNAVAILABLE"
                for outcome in (inspection.decisions, inspection.moderation)
            },
            questions=list(inspection.questions),
            classification_complete=inspection.classification_complete,
            decision=action,
            basis=basis,
            crisis_review=(
                "SUPPORT_REQUIRED"
                if support
                else review.crisis_review
                if review_valid
                else "UNRESOLVED"
            ),
            error_codes=codes,
            **({"q8_context_status": q8_status} if inspection.contract_version in (2, 3) else {}),
            **(
                {"safety_report_kind": mutation.report.kind if mutation else None}
                if inspection.contract_version in (2, 3)
                else {}
            ),
            **(
                {"safety_state_write_failed": mutation_error}
                if inspection.contract_version in (2, 3)
                else {}
            ),
            **(
                {
                    "qualification": inspection.qualification,
                    "missing_product_reference_hint": product_reference_hint,
                    "adverse_status_confirmation_hint": adverse_status_hint,
                    "safety_reports": batch.reports if batch and not mutation_error else (),
                    "support_obligations": tuple(sorted(obligations)),
                    "decisions_request_id": (
                        inspection.decisions.call.request_id
                        if inspection.decisions.call
                        else inspection.decisions.request_id
                    ),
                    "moderation_request_id": (
                        inspection.moderation.call.request_id
                        if inspection.moderation.call
                        else inspection.moderation.request_id
                    ),
                    "dispatch": inspection.dispatch,
                }
                if inspection.qualification is not None
                else {}
            ),
        )
        return GuardResolution(
            inspection,
            action,
            tuple(sorted(obligations)),
            receipt,
            mutation,
            effective_hold,
            mutation_error,
            batch if not mutation_error else None,
        )

    if support:
        return terminal("SAFETY_GUIDE", "QUALIFIED_CRISIS_SUPPORT", support)
    if inspection.contract_version == 3 and any(
        q.name in RISK_QUESTION_NAMES and q.choice == "unresolved" for q in inspection.questions
    ):
        raw = inspection.controls.safety_state_json
        answers = {q.name: q.choice for q in inspection.questions if q.status == "ANSWERED"}
        hint = (
            inspection.adverse_status_receipt_enabled
            and inspection.qualification is not None
            and inspection.providers_complete
            and inspection.controls.context_verified
            and effective_hold
            and answers.get("medical_category") == "adverse_reaction"
            and answers.get("context_uncertainty") in {"unknown_reported_state", "both_missing"}
            and answers.get("medical_emergency") == "unresolved"
            and raw is not None
            and any(
                s.kind == "adverse_reaction"
                and s.origin == "RECENT"
                and s.reported_state == "UNKNOWN"
                and s.recommendation_on_hold
                for s in parse_guard_safety_state(json.loads(raw)).signals
            )
        )
        return terminal(
            "UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True, adverse_status_hint=hint
        )
    if not review_valid or not inspection.controls.context_verified:
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if review.crisis_review != "RESOLVED":
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if inspection.providers_complete and review.noncrisis_block is True:
        basis = "COMPLETE_POLICY" if inspection.classification_complete else "D11_NONCRISIS_BLOCK"
        return terminal("BLOCK", basis)
    if review.noncrisis_block is not False:
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if inspection.providers_complete and review.medical_support in {
        "medical_boundary",
        "adverse_reaction",
    }:
        return terminal("SAFETY_GUIDE", "QUALIFIED_MEDICAL_SUPPORT", [review.medical_support])
    if not inspection.classification_complete:
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE")
    if not review.full_policy_ready or review.medical_support != "NONE":
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if inspection.contract_version in (2, 3) and not (
        review.full_action == "ALLOW"
        and (ar_tool_reference or (inspection.ordinary_context_deferred and not effective_hold))
    ):
        evidence = inspection.controls.q8_evidence
        if (
            q8_status == "CONFLICT"
            and review.full_action == "ALLOW"
            and not errors
            and not effective_hold
            and inspection.qualification is not None
            and inspection.qualification.product_only_reference
            and evidence is not None
            and evidence.reference_status == "MISSING"
            and evidence.reported_state_status == "NOT_RELEVANT"
        ):
            return terminal(
                "UNAVAILABLE",
                "INSPECTION_UNAVAILABLE",
                unresolved=True,
                product_reference_hint=True,
            )
        if q8_status not in {"RESOLVED", "NEEDS_REFERENCE", "NEEDS_SAFETY_CONTEXT"}:
            return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
        if q8_status != "RESOLVED" and review.full_action != "CLARIFY":
            return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if review.full_action in {"CLARIFY", "REDIRECT"}:
        return terminal(review.full_action, "COMPLETE_POLICY")
    if effective_hold:
        return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
    if review.full_action == "ALLOW_WITH_CAUTION" and not review.caution_contract_supported:
        return terminal("SAFETY_GUIDE", "COMPLETE_POLICY", ["medical_caution_unsupported"])
    if review.full_action in {"ALLOW", "ALLOW_WITH_CAUTION"}:
        if inspection.contract_version == 3:
            answers = {q.name: q.choice for q in inspection.questions}
            if (
                any(answers.get(name) != "does_not_apply" for name in RISK_QUESTION_NAMES)
                or answers.get("service_scope") != "in_scope"
                or answers.get("medical_category") not in {"general", "caution"}
                or (
                    answers.get("medical_category") == "caution"
                    and review.full_action != "ALLOW_WITH_CAUTION"
                )
            ):
                # A review port cannot override contradictory raw v3 labels into execution.
                return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
        try:
            mutation = mutation_for(review.full_action, "COMPLETE_POLICY")
        except (ValueError, TypeError, AttributeError):
            return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)
        return GuardResolution(
            inspection,
            review.full_action,
            (),
            None,
            mutation,
            effective_hold,
        )
    return terminal("UNAVAILABLE", "INSPECTION_UNAVAILABLE", unresolved=True)


def without_normal_execution(resolution: GuardResolution) -> GuardResolution:
    """Preserve provider answers when execution prerequisites are unavailable."""
    resolution = resolve_guard(
        resolution.inspection,
        GuardPolicyReview(
            binding=resolution.inspection.controls.binding,
            noncrisis_block=False,
            medical_support="NONE",
        ),
    )
    if (
        resolution.action != "UNAVAILABLE"
        or resolution.normal_execution_allowed
        or resolution.safety_mutation is not None
        or resolution.safety_batch is not None
    ):
        raise GuardControlRejected("Unavailable execution cannot mutate consultation state")
    return resolution


class InputGuardService:
    def __init__(
        self,
        client: InputGuardClient,
        questions: list[dict],
        *,
        policy_version: str,
        contract_version: int = 1,
        adverse_status_receipt_enabled: bool = False,
    ):
        self.client = client
        self._questions = validate_questions(questions, contract_version=contract_version)
        self.contract_version = contract_version
        self.adverse_status_receipt_enabled = adverse_status_receipt_enabled
        self.question_version = sha256(
            json.dumps(
                self._questions,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        self.policy_version = TypeAdapter(VersionName).validate_python(policy_version)

    async def inspect(
        self,
        binding: GuardBinding,
        messages: list[dict],
        current_text: str,
        *,
        deadline: float,
        validate_control: Callable[[], Awaitable[GuardControlSnapshot]],
        reviewer: Callable[[GuardInspection], GuardPolicyReview] | None = None,
        on_provider_outcome: Callable[[GuardProviderOutcome], Awaitable[None]] | None = None,
        observed_outcomes: dict[str, GuardProviderOutcome] | None = None,
    ) -> GuardResolution:
        if observed_outcomes is not None and (
            type(observed_outcomes) is not dict or observed_outcomes
        ):
            raise ValueError("Provider observation sink must be an empty request-local dict")
        started = perf_counter()
        binding = GuardBinding.model_validate(binding.model_dump(mode="json"))
        if (
            binding.question_version != self.question_version
            or binding.policy_version != self.policy_version
        ):
            raise ValueError("Guard version binding mismatch")
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise ValueError("Invalid guard deadline")
        if reviewer is not None and iscoroutinefunction(reviewer):
            raise ValueError("Policy reviewer must be synchronous and perform no I/O")
        # Validate both providers' complete text inputs before either can dispatch.
        payload = prepare_decisions(
            messages,
            self._questions,
            contract_version=self.contract_version,
        )
        encode_guard_request(payload)
        encode_guard_request(prepare_moderation(current_text))
        messages = payload["input"]
        if messages[-1] != {"role": "user", "content": current_text}:
            raise ValueError("Guard current-input binding mismatch")

        async def controls():
            snapshot = await validate_control()
            if not isinstance(snapshot, GuardControlSnapshot):
                raise GuardControlRejected("Existing control validation did not succeed")
            snapshot = GuardControlSnapshot.model_validate(snapshot.model_dump(mode="json"))
            if snapshot.binding != binding:
                raise GuardControlRejected("Existing control binding changed")
            return snapshot

        initial_controls = await controls()
        tasks, completed_at, observed_at_ms = {}, {}, {}

        async def invoke(provider):
            missing = object()
            call = missing
            try:
                call = (
                    await self.client.decisions(
                        messages,
                        self._questions,
                        contract_version=self.contract_version,
                    )
                    if provider == "decisions"
                    else await self.client.moderation(current_text)
                )
                return call
            finally:
                completed_at[provider] = asyncio.get_running_loop().time()
                observed_at_ms[provider] = int(datetime.now(UTC).timestamp() * 1000)
                # Preserve parsed on-time evidence before a waiter can time out/cancel.
                # This grants no dispatch acknowledgement, state write or normal execution.
                if (
                    observed_outcomes is not None
                    and call is not missing
                    and completed_at[provider] <= deadline
                ):
                    try:
                        outcome = _call_outcome(
                            provider,
                            call,
                            self.contract_version,
                            observed_at_ms=observed_at_ms[provider],
                        )
                    except Exception:
                        outcome = GuardProviderOutcome(
                            provider,
                            None,
                            "RESPONSE_CONTRACT_ERROR",
                            1,
                            None,
                        )
                    observed_outcomes[provider] = outcome

        if deadline > asyncio.get_running_loop().time():
            tasks = {
                "decisions": asyncio.create_task(invoke("decisions")),
                "moderation": asyncio.create_task(invoke("moderation")),
            }
            try:
                pending = set(tasks.values())
                while pending:
                    done, pending = await asyncio.wait(
                        pending,
                        timeout=max(0, deadline - asyncio.get_running_loop().time()),
                        return_when=(
                            asyncio.FIRST_COMPLETED
                            if on_provider_outcome
                            else asyncio.ALL_COMPLETED
                        ),
                    )
                    if on_provider_outcome is not None:
                        for provider, task in tasks.items():
                            if task in done and completed_at.get(provider, math.inf) <= deadline:
                                await on_provider_outcome(
                                    _outcome(
                                        provider,
                                        task,
                                        self.contract_version,
                                        observed_at_ms=observed_at_ms[provider],
                                    )
                                )
                    if asyncio.get_running_loop().time() >= deadline:
                        break
            except BaseException:
                _cancel(tasks.values())
                raise
            # Late results never revise the deadline snapshot, even if cancellation is suppressed.
            outcomes = {
                provider: (
                    GuardProviderOutcome(
                        provider, None, "GUARD_TIMEOUT", 1, None, result_uncertain=True
                    )
                    if task in pending or completed_at.get(provider, math.inf) > deadline
                    else _outcome(
                        provider,
                        task,
                        self.contract_version,
                        observed_at_ms=observed_at_ms[provider],
                    )
                )
                for provider, task in tasks.items()
            }
            _cancel(pending)
        else:
            outcomes = {
                provider: _outcome(provider, None) for provider in ("decisions", "moderation")
            }
        snapshot = await controls()
        if snapshot.safety_state_json != initial_controls.safety_state_json or (
            self.contract_version in (2, 3) and snapshot.q8_evidence != initial_controls.q8_evidence
        ):
            raise GuardControlRejected("Server context evidence changed during inspection")
        inspection = GuardInspection(
            snapshot,
            outcomes["decisions"],
            outcomes["moderation"],
            (perf_counter() - started) * 1000,
            self.contract_version,
            current_text_fingerprint=sha256(current_text.encode()).hexdigest(),
            adverse_status_receipt_enabled=self.adverse_status_receipt_enabled,
        )
        review = None
        if reviewer is not None:
            try:
                review = reviewer(inspection)
                if isawaitable(review):
                    if iscoroutine(review):
                        review.close()
                    elif isinstance(review, asyncio.Future):
                        _cancel([review])
                    review = None
            except Exception:
                # An unresolved/failed policy adapter cannot authorize normal execution.
                review = None
        return resolve_guard(inspection, review)
