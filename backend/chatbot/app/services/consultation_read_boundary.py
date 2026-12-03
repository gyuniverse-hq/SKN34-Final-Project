"""Shared read protection and v1 projection for both comparison arms."""

from dataclasses import replace

from app.services.consultation_execution_contract import bound_product_references
from app.services.consultation_request_contract import ContractViolation


def bind_request_scope(request, principal_key, packet, *, prefix=""):
    scope = packet.authority.scope
    state = packet.envelope.state
    if (
        packet.envelope.request is not request
        or scope.principal_key != principal_key
        or packet.budget.request_id != scope.request_id
        or request.request_id is not None
        and request.request_id != scope.request_id
        or request.conversation_id != scope.conversation_id
        or request.expected_conversation_version != scope.conversation_version
        or state.plan_id is not None
        and (state.plan_id, state.version) != (scope.plan_id, scope.plan_version)
        or state.plan_id is None
        and scope.plan_version != 1
    ):
        raise ContractViolation(prefix + "request_scope_mismatch")
    receipt = request._g7_execution
    if packet.runtime.g7_execution is not receipt:
        raise ContractViolation(prefix + "execution_receipt_mismatch")
    if receipt is not None and (
        not principal_key.startswith("user:") or scope.conversation_id is None
    ):
        raise ContractViolation(prefix + "execution_receipt_mismatch")
    if scope.conversation_id is not None and (
        receipt is None
        or receipt.owner_id != principal_key.removeprefix("user:")
        or receipt.conversation_id != scope.conversation_id
        or receipt.request_id != scope.request_id
    ):
        raise ContractViolation(prefix + "execution_receipt_mismatch")
    if packet.runtime.memories != request._consultation_memories:
        raise ContractViolation(prefix + "memory_snapshot_mismatch")


def guarded_authority(request, authority):
    async def check_active():
        if await authority.check_active() is not None:
            raise ContractViolation("invalid_active_guard_result")
        if request._g7_execution is not None:
            await request._g7_execution.check_active()

    return replace(authority, check_active=check_active)


def project_read_response(request, payload):
    response = payload.model_copy(deep=True)
    response._consultation_parent = request._consultation_parent
    if response._owned_look_context is None:
        response._owned_look_context = request._owned_look_context
    if response._product_style_context is None:
        response._product_style_context = request._product_style_context
    if response.chat_context is None and request.chat_context is not None:
        response.chat_context = request.chat_context.model_copy(deep=True)
    return response


def validate_pending_read(execution, pending, *, prefix=""):
    references = bound_product_references(execution.input)
    ingredients = next(
        (
            c.value
            for c in execution.input.task.effective_conditions
            if c.field == "ingredient_conditions"
        ),
        [],
    )
    expected = [
        {"ingredient_name": c.ingredient_name, "operator": c.operator}
        for c in pending.ingredient_conditions
    ]
    if (
        execution.request.capability != "product"
        or execution.request.operation != "ingredient_check"
        or len(references) != 1
        or references[0].product_id != pending.product_id
        or ingredients != expected
    ):
        raise ContractViolation(prefix + "pending_target_or_conditions_changed")
