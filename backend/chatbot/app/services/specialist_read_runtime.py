"""Request-scoped read clients. No routing, retries, session repositories or writers."""

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal

from app.core.request_budget import BudgetExceeded, CallUsage
from app.schemas.consultation_execution import ExecutionEnvelope
from app.schemas.memory import ConsultationMemory
from app.services.consultation_execution_contract import guard_execution


@dataclass(frozen=True)
class ModelAccounting:
    """Server-supplied quote and actual-usage pricing; no implicit/free provider rates."""

    quote: Callable[[object, int], CallUsage]
    measure: Callable[[dict], CallUsage]
    max_output_tokens: int

    def __post_init__(self):
        if not callable(self.quote) or not callable(self.measure):
            raise ValueError("Quote and measured usage pricing are required")
        if type(self.max_output_tokens) is not int or self.max_output_tokens < 1:
            raise ValueError("An explicit output limit is required")


@dataclass(frozen=True)
class SpecialistRuntime:
    catalog: object | None = field(default=None, repr=False)
    skincare: object | None = field(default=None, repr=False)
    llm: object | None = field(default=None, repr=False)
    knowledge: object | None = field(default=None, repr=False)
    model_accounting: ModelAccounting | None = field(default=None, repr=False)
    knowledge_accounting: ModelAccounting | None = field(default=None, repr=False)
    embedding_accounting: ModelAccounting | None = field(default=None, repr=False)
    # None is unavailable; () is an authorized, empty selection. Never use legacy memories.
    memories: tuple[ConsultationMemory, ...] | None = field(default=None, repr=False)
    g7_execution: object | None = field(default=None, repr=False)


async def metered_call(
    execution, method, args, kwargs, *, kind="read", accounting=None, output=0, usage=None
):
    return await metered_request_call(
        execution.budget,
        lambda: guard_execution(execution),
        execution.request.task_id,
        method,
        args,
        kwargs,
        kind=kind,
        accounting=accounting,
        output=output,
        usage=usage,
    )


async def metered_request_call(
    budget,
    check_active,
    task_id,
    method,
    args,
    kwargs,
    *,
    kind="read",
    accounting=None,
    output=0,
    usage=None,
    semantic_repair=False,
):
    """Also meter semantic planning before an executable task exists."""
    budget.check_time()
    async with asyncio.timeout(budget.remaining_seconds):
        await check_active()
    if kind != "read" and accounting is None:
        raise BudgetExceeded("cost_unknown")
    quote = accounting.quote((args, kwargs), output) if accounting else CallUsage(0, 0, Decimal(0))
    if not isinstance(quote, CallUsage) or quote.output_tokens < output:
        raise BudgetExceeded("invalid_cost_quote")
    reservation = budget.reserve(
        kind,
        task_id=task_id,
        tokens=quote.tokens,
        cost_usd=quote.cost_usd,
        semantic_repair=semantic_repair,
    )
    try:
        async with asyncio.timeout(budget.remaining_seconds):
            result = await method(*args, **kwargs)
        actual = accounting.measure(usage(result)) if accounting else CallUsage(0, 0, Decimal(0))
        if not isinstance(actual, CallUsage):
            raise BudgetExceeded("usage_unknown")
    except BaseException:
        budget.abandon(reservation)
        raise
    budget.settle(reservation, actual)
    async with asyncio.timeout(budget.remaining_seconds):
        await check_active()
    return result


class ReadClient:
    def __init__(self, client, execution: ExecutionEnvelope, methods, observations=None):
        self._client, self._execution, self._methods = client, execution, frozenset(methods)
        self._observations = observations

    def __getattr__(self, name):
        if name not in self._methods:
            raise AttributeError(f"Not an allowed specialist read: {name}")
        method = getattr(self._client, name)

        async def read(*args, **kwargs):
            result = await metered_call(self._execution, method, args, kwargs)
            if self._observations is not None:
                self._observations.append(
                    (name, deepcopy(args), deepcopy(kwargs), deepcopy(result))
                )
            return result

        return read


class ReadModel:
    def __init__(self, client, execution, accounting):
        self._client, self._execution, self._accounting = client, execution, accounting

    @property
    def configured(self):
        return bool(self._client and self._client.configured and self._accounting)

    async def complete(self, messages):
        if self._accounting is None or not callable(
            getattr(self._client, "complete_with_usage", None)
        ):
            raise BudgetExceeded("cost_unknown")
        result = await metered_call(
            self._execution,
            self._client.complete_with_usage,
            (messages,),
            {"max_output_tokens": self._accounting.max_output_tokens},
            kind="model",
            accounting=self._accounting,
            output=self._accounting.max_output_tokens,
            usage=lambda result: result[1],
        )
        return result[0]

    async def complete_with_tools(self, messages, tools, *, required_tool=None):
        # Specialist metadata selection is not an executable Tool/AR plan.
        if (
            len(tools) != 1
            or tools[0].get("function", {}).get("name") != "select_looks"
            or required_tool != "select_looks"
        ):
            raise BudgetExceeded("model_tool_outside_read_scope")
        if self._accounting is None:
            raise BudgetExceeded("cost_unknown")
        return await metered_call(
            self._execution,
            self._client.complete_with_tools,
            (messages, tools),
            {
                "required_tool": required_tool,
                "max_output_tokens": self._accounting.max_output_tokens,
            },
            kind="model",
            accounting=self._accounting,
            output=self._accounting.max_output_tokens,
            usage=lambda result: result[0].get("usage"),
        )


class KnowledgeModel:
    def __init__(self, client, execution, accounting):
        self._client, self._execution, self._accounting = client, execution, accounting

    async def run(self, stage, prompt, value, schema, max_tokens):
        if self._accounting is None or max_tokens > self._accounting.max_output_tokens:
            raise BudgetExceeded("cost_unknown")
        return await metered_call(
            self._execution,
            self._client.run,
            (stage, prompt, value, schema, max_tokens),
            {},
            kind="model",
            accounting=self._accounting,
            output=max_tokens,
            usage=lambda result: result.usage,
        )


class KnowledgeReads:
    def __init__(self, client, execution, accounting):
        self._client, self._execution, self._accounting = client, execution, accounting

    async def search(self, question, strategy):
        return await metered_call(
            self._execution,
            self._client.search,
            (question, strategy),
            {},
            kind="embedding",
            accounting=self._accounting,
            usage=lambda result: {
                "input_tokens": result.embedding_input_tokens,
                "output_tokens": 0,
            },
        )

    async def context(self, locations):
        return await metered_call(self._execution, self._client.context, (locations,), {})
