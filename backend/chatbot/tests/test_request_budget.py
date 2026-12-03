"""Synthetic prices/usage only. No provider calls and no approved paid-call budget."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.request_budget import (
    BudgetExceeded,
    BudgetLimits,
    CallUsage,
    RequestBudget,
)


def budget(**changes):
    limits = BudgetLimits(
        timeout_seconds=80,
        calls=10,
        model_calls=5,
        tokens=1000,
        cost_usd=Decimal("1"),
        semantic_repairs=1,
        read_retries_per_task=1,
    )
    return RequestBudget(uuid4(), replace(limits, **changes))


def denied(code, function, *args, **kwargs):
    with pytest.raises(BudgetExceeded) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code


@pytest.mark.parametrize("kind", ["model", "embedding", "evaluation"])
def test_cost_must_be_known_before_every_paid_category(kind):
    ledger = budget()
    denied("cost_unknown", ledger.reserve, kind, task_id="P1")
    assert ledger.snapshot().calls == 0


def test_reservation_limits_pending_calls_then_settles_actual_usage():
    ledger = budget(tokens=100, cost_usd=Decimal("0.1"))
    first = ledger.reserve("model", task_id="P1", tokens=80, cost_usd=Decimal("0.08"))
    denied(
        "token_limit",
        ledger.reserve,
        "evaluation",
        task_id="K1",
        tokens=30,
        cost_usd=Decimal("0.01"),
    )
    denied(
        "cost_limit", ledger.reserve, "embedding", task_id="K1", tokens=10, cost_usd=Decimal("0.03")
    )
    ledger.settle(first, CallUsage(30, 10, Decimal("0.04"), cached_input_tokens=20))
    state = ledger.snapshot()
    assert (state.input_tokens, state.output_tokens, state.cached_input_tokens) == (30, 10, 20)
    assert state.cost_usd == Decimal("0.04") and state.reserved_tokens == 0
    next_call = ledger.reserve("evaluation", task_id="K1", tokens=60, cost_usd=Decimal("0.06"))
    ledger.settle(next_call, CallUsage(40, 20, Decimal("0.06")))
    assert ledger.snapshot().cost_usd == Decimal("0.10")


def test_all_model_categories_share_the_same_model_call_limit():
    ledger = budget(model_calls=2)
    ledger.reserve("embedding", task_id="P1", cost_usd=Decimal(0))
    ledger.reserve("evaluation", task_id="P1", cost_usd=Decimal(0))
    denied("model_call_limit", ledger.reserve, "model", task_id="P1", cost_usd=Decimal(0))
    state = ledger.snapshot()
    assert state.model_calls == 2 and dict(state.calls_by_kind) == {"embedding": 1, "evaluation": 1}


def test_reads_and_model_calls_share_total_call_limit():
    ledger = budget(calls=2)
    ledger.reserve("read", task_id="P1")
    ledger.reserve("model", task_id="K1", cost_usd=Decimal(0))
    denied("call_limit", ledger.reserve, "read", task_id="P2")


def test_semantic_repairs_share_one_counter_across_tasks():
    ledger = budget()
    ledger.reserve("model", task_id="P1", cost_usd=Decimal(0), semantic_repair=True)
    denied(
        "semantic_repair_limit",
        ledger.reserve,
        "model",
        task_id="K1",
        cost_usd=Decimal(0),
        semantic_repair=True,
    )
    assert ledger.snapshot().semantic_repairs == 1


def test_transient_read_retry_is_separate_but_still_consumes_shared_budget():
    ledger = budget()
    denied("retry_without_initial_read", ledger.reserve, "read", task_id="P1", retry=True)
    first = ledger.reserve("read", task_id="P1")
    ledger.abandon(first)
    retry = ledger.reserve("read", task_id="P1", retry=True)
    ledger.settle(retry, CallUsage(0, 0, Decimal(0)))
    denied("read_retry_limit", ledger.reserve, "read", task_id="P1", retry=True)
    state = ledger.snapshot()
    assert state.calls == 2 and dict(state.read_retries) == {"P1": 1}
    assert state.usage_complete


def test_deadline_is_absolute_and_does_not_reset_after_a_child_call():
    clock = [10.0]
    ledger = RequestBudget(uuid4(), budget()._limits, clock=lambda: clock[0])
    call = ledger.reserve("read", task_id="P1")
    clock[0] = 80.0
    ledger.settle(call, CallUsage(0, 0, Decimal(0)))
    assert ledger.deadline == 90 and ledger.remaining_seconds == 10
    clock[0] = 90.0
    denied("deadline_exceeded", ledger.reserve, "read", task_id="P2")


def test_settlement_after_deadline_still_records_actual_cost():
    clock = [0.0]
    ledger = RequestBudget(uuid4(), budget()._limits, clock=lambda: clock[0])
    call = ledger.reserve("model", task_id="P1", tokens=20, cost_usd=Decimal("0.1"))
    clock[0] = 100.0
    ledger.settle(call, CallUsage(10, 5, Decimal("0.08")))
    assert ledger.snapshot().cost_usd == Decimal("0.08")
    denied("deadline_exceeded", ledger.reserve, "read", task_id="P2")


def test_cancelled_paid_usage_is_unknown_not_free_or_fabricated_actual_tokens():
    ledger = budget()
    call = ledger.reserve("model", task_id="P1", tokens=100, cost_usd=Decimal("0.1"))
    ledger.abandon(call)
    state = ledger.snapshot()
    assert not state.usage_complete
    assert state.input_tokens == state.output_tokens == 0 and state.cost_usd == 0
    assert state.unknown_tokens == 100 and state.unknown_cost_usd == Decimal("0.1")
    denied("usage_unknown", ledger.reserve, "evaluation", task_id="K1", cost_usd=Decimal(0))
    # An unrelated free read can continue while paid calls are stopped.
    ledger.reserve("read", task_id="P2")


def test_unsettled_calls_are_not_reported_as_complete_usage():
    ledger = budget()
    ledger.reserve("model", task_id="P1", cost_usd=Decimal("0.1"))
    assert not ledger.snapshot().usage_complete


@pytest.mark.parametrize(
    "usage", [CallUsage(11, 0, Decimal("0.05")), CallUsage(1, 0, Decimal("0.11"))]
)
def test_actual_usage_over_reservation_is_recorded_and_stops_more_calls(usage):
    ledger = budget()
    call = ledger.reserve("model", task_id="P1", tokens=10, cost_usd=Decimal("0.1"))
    denied("reservation_exceeded", ledger.settle, call, usage)
    state = ledger.snapshot()
    assert state.input_tokens == usage.input_tokens and state.cost_usd == usage.cost_usd
    denied("reservation_exceeded", ledger.reserve, "read", task_id="P2")


def test_foreign_forged_and_double_settlement_are_rejected():
    first, second = budget(), budget()
    call = first.reserve("read", task_id="P1")
    for ledger, token in ((second, call), (first, replace(call))):
        with pytest.raises(ValueError):
            ledger.settle(token, CallUsage(0, 0, Decimal(0)))
    first.settle(call, CallUsage(0, 0, Decimal(0)))
    with pytest.raises(ValueError):
        first.abandon(call)


def test_parallel_reservations_cannot_overspend_the_shared_cap():
    ledger = budget(cost_usd=Decimal("0.1"))

    def reserve(task):
        try:
            return ledger.reserve("model", task_id=task, cost_usd=Decimal("0.06"))
        except BudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = list(pool.map(reserve, ("P1", "K1")))
    assert sum(token is not None for token in accepted) == 1
    assert ledger.snapshot().reserved_cost_usd == Decimal("0.06")


@pytest.mark.parametrize(
    "field,value",
    [
        ("calls", True),
        ("tokens", -1),
        ("cost_usd", 0.1),
        ("cost_usd", Decimal("NaN")),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", 0),
        ("semantic_repairs", -1),
        ("read_retries_per_task", 1.5),
    ],
)
def test_invalid_budget_values_are_not_silently_coerced(field, value):
    with pytest.raises(ValueError):
        budget(**{field: value})


def test_cached_tokens_are_not_counted_twice_or_accepted_outside_input():
    with pytest.raises(ValueError):
        CallUsage(5, 0, Decimal(0), cached_input_tokens=6)
    assert CallUsage(10, 5, Decimal(0), cached_input_tokens=8).tokens == 15
