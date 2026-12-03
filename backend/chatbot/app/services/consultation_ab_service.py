"""Opt-in AB boundary adapter; no global planner, retry owner or persistent state."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from app.core.errors import ApiError
from app.core.request_budget import BudgetExceeded, BudgetSnapshot, RequestBudget
from app.schemas.chat import ChatRequest, ChatResponse
from app.schemas.consultation_execution import (
    ExecutionAuthority,
    MemorySelection,
    ValidatedSpecialistResult,
)
from app.schemas.consultation_request import Condition, RequestEnvelope, SemanticProposal
from app.schemas.consultation_task import TaskBinding
from app.schemas.specialist_read import NativeReadContext
from app.services.consultation_execution_contract import (
    prepare_executions,
)
from app.services.consultation_read_boundary import (
    bind_request_scope,
    guarded_authority,
    project_read_response,
    validate_pending_read,
)
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_specialist_service import execute_specialist_read
from app.services.consultation_task_adapter import fingerprint
from app.services.specialist_read_runtime import SpecialistRuntime


@dataclass(frozen=True)
class ABReadPlan:
    """Prepared server input, never accepted through ChatRequest or model JSON.

    The source owns semantic preparation and supplies its existing request ledger.
    It must not reconstruct missing legacy conditions or display order here.
    """

    envelope: RequestEnvelope = field(repr=False)
    proposal: SemanticProposal = field(repr=False)
    authority: ExecutionAuthority = field(repr=False)
    budget: RequestBudget = field(repr=False)
    runtime: SpecialistRuntime = field(repr=False)
    native_context: NativeReadContext = field(default_factory=NativeReadContext, repr=False)
    memory_selection: tuple[MemorySelection, ...] = ()
    bindings: tuple[TaskBinding, ...] = ()
    sources: Mapping[str, ValidatedSpecialistResult] = field(default_factory=dict, repr=False)
    memory_inputs: Mapping[str, Condition] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ABReadEvent:
    boundary: str
    outcome: str
    rejection_code: str | None
    result: ValidatedSpecialistResult | None = field(repr=False)
    budget: BudgetSnapshot


class ABReadConnector:
    """Consume one already-prepared task at an existing AB branch.

    A synchronous server source returns None only for an unselected boundary.
    Once selected, invalid/unsupported work must never fall through to legacy I/O.
    No model interpretation or automatic retry is performed by this connector.
    """

    def __init__(
        self,
        source: Callable[[ChatRequest, str, str | None], ABReadPlan | None],
        *,
        observe: Callable[[ABReadEvent], None] | None = None,
    ):
        self._source, self._observe = source, observe

    def _event(self, boundary, plan, *, result=None, code=None, direct=False):
        if self._observe:
            self._observe(
                ABReadEvent(
                    boundary,
                    result.result.outcome if result else "direct" if direct else "rejected",
                    code,
                    result,
                    plan.budget.snapshot(),
                )
            )

    @staticmethod
    def _bound(request, principal_key, plan):
        bind_request_scope(request, principal_key, plan, prefix="ab_")

    async def answer(self, request, principal_key, boundary, *, capability=None, pending=None):
        before = fingerprint(request.model_dump(mode="json"))
        plan = self._source(request, boundary, capability)
        if fingerprint(request.model_dump(mode="json")) != before:
            raise ApiError(422, "Consultation preparation changed", "consultation_plan_invalid")
        if plan is None:
            return None
        if not isinstance(plan, ABReadPlan):
            raise ApiError(422, "Consultation preparation is invalid", "consultation_plan_invalid")
        try:
            self._bound(request, principal_key, plan)
            authority = guarded_authority(request, plan.authority)
            proposed = (*plan.proposal.new_tasks, *plan.proposal.changes)
            task_ids = tuple(
                item.task_id
                for item in proposed
                if getattr(item, "operation", None) not in {"withdraw", "preserve"}
            )
            if plan.proposal.mode == "tasks" and len(task_ids) != 1:
                raise ContractViolation("ab_single_task_boundary_required")
            if plan.proposal.mode == "direct" and (
                capability not in {None, "general"}
                or plan.bindings
                or plan.sources
                or plan.memory_selection
                or plan.native_context != NativeReadContext()
            ):
                raise ContractViolation("ab_direct_boundary_mismatch")
            task_id = task_ids[0] if task_ids else None
            prepared = await prepare_executions(
                plan.proposal,
                plan.envelope,
                authority,
                plan.budget,
                memory_selection=plan.memory_selection,
                bindings={task_id: plan.bindings} if task_id else None,
                sources=plan.sources,
                native_contexts={task_id: plan.native_context} if task_id else None,
                memory_inputs=plan.memory_inputs,
            )
            if prepared.decision.mode == "direct":
                if pending is not None:
                    raise ContractViolation("ab_pending_requires_specialist_task")
                async with asyncio.timeout(plan.budget.remaining_seconds):
                    await authority.check_active()
                self._bound(request, principal_key, plan)
                if fingerprint(request.model_dump(mode="json")) != before:
                    raise ContractViolation("ab_request_changed_during_read")
                self._event(boundary, plan, direct=True)
                return project_read_response(
                    request, ChatResponse(answer=prepared.decision.answer, products=[])
                )
            execution = prepared.executions[0]
            if capability and execution.request.capability != capability:
                raise ContractViolation("ab_branch_capability_mismatch")
            if (
                boundary == "parent"
                and request._product_contract_required
                and capability == "product"
            ):
                operation = request._product_operation
                allowed = {
                    "detail": {"detail", "price", "ingredient_check", "ingredient_compare"},
                    "search": {"search", "refine", "recommend_profile"},
                    "compare": {"compare"},
                }
                requirement = next(
                    (
                        c.value
                        for c in execution.input.task.effective_conditions
                        if c.field == "product_requirement"
                    ),
                    {},
                )
                if (
                    operation is not None
                    and execution.request.operation not in allowed.get(operation, set())
                    or request._product_requirement is not None
                    and request._product_requirement.model_dump(exclude_none=True) != requirement
                ):
                    raise ContractViolation("ab_parent_product_contract_changed")
            if pending is not None:
                validate_pending_read(execution, pending, prefix="ab_")
            result = await execute_specialist_read(execution, plan.runtime)
            self._bound(request, principal_key, plan)
            if fingerprint(request.model_dump(mode="json")) != before:
                raise ContractViolation("ab_request_changed_during_read")
            payload = result.result.payload
            if not isinstance(payload, ChatResponse):
                raise ContractViolation("ab_chat_response_required")
            response = project_read_response(request, payload)
            response._specialist_read_result = (result.result, result.result_fingerprint)
            self._event(boundary, plan, result=result)
            return response
        except ContractViolation as exc:
            self._event(boundary, plan, code=exc.code)
            raise ApiError(
                422, "Consultation plan could not be validated", "consultation_plan_invalid"
            ) from exc
        except (BudgetExceeded, TimeoutError) as exc:
            self._event(boundary, plan, code=getattr(exc, "code", "deadline_exceeded"))
            raise ApiError(
                503, "Consultation execution limit reached", "consultation_budget_exceeded"
            ) from exc
