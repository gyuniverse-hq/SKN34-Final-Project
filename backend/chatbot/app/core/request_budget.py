"""One in-process request ledger, shared by reads, models, evaluation and retries."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

CallKind = Literal["specialist", "read", "model", "embedding", "evaluation"]
MODEL_KINDS = {"model", "embedding", "evaluation"}
READ_KINDS = {"read", "specialist"}


class BudgetExceeded(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Counts must be nonnegative integers")


def _money(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("USD amounts must be finite nonnegative Decimals")


@dataclass(frozen=True)
class BudgetLimits:
    timeout_seconds: float
    calls: int
    model_calls: int
    tokens: int
    cost_usd: Decimal
    semantic_repairs: int
    read_retries_per_task: int

    def __post_init__(self):
        if isinstance(self.timeout_seconds, bool) or not isfinite(self.timeout_seconds):
            raise ValueError("Invalid timeout")
        if self.timeout_seconds <= 0:
            raise ValueError("Timeout must be positive")
        for value in (
            self.calls,
            self.model_calls,
            self.tokens,
            self.semantic_repairs,
            self.read_retries_per_task,
        ):
            _count(value)
        _money(self.cost_usd)


@dataclass(frozen=True)
class CallUsage:
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    cached_input_tokens: int = 0

    def __post_init__(self):
        for value in (self.input_tokens, self.output_tokens, self.cached_input_tokens):
            _count(value)
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("Cached input tokens are a subset of input tokens")
        _money(self.cost_usd)

    @property
    def tokens(self):
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class Reservation:
    id: UUID
    kind: CallKind
    task_id: str
    tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class BudgetSnapshot:
    calls: int
    model_calls: int
    calls_by_kind: tuple[tuple[str, int], ...]
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    cost_usd: Decimal
    unknown_tokens: int
    unknown_cost_usd: Decimal
    reserved_tokens: int
    reserved_cost_usd: Decimal
    semantic_repairs: int
    read_retries: tuple[tuple[str, int], ...]
    usage_complete: bool
    blocked_reason: str | None


class RequestBudget:
    """Reserve before I/O, settle even on cancellation. There is no child/reset budget."""

    def __init__(self, request_id: UUID, limits: BudgetLimits, *, clock: Callable = monotonic):
        if not isinstance(request_id, UUID):
            raise ValueError("A server request ID is required")
        self._request_id = request_id
        self._limits = limits
        self._clock = clock
        self._deadline = clock() + limits.timeout_seconds
        self._lock = Lock()
        self._pending: dict[UUID, Reservation] = {}
        self._calls: Counter = Counter()
        self._reads: Counter = Counter()
        self._retries: Counter = Counter()
        self._repairs = 0
        self._input = self._output = self._cached = 0
        self._cost = Decimal(0)
        self._unknown_tokens = 0
        self._unknown_cost = Decimal(0)
        self._usage_complete = True
        self._blocked: str | None = None

    @property
    def request_id(self):
        return self._request_id

    @property
    def deadline(self):
        return self._deadline

    @property
    def remaining_seconds(self):
        return max(0.0, self._deadline - self._clock())

    def check_time(self):
        if self.remaining_seconds <= 0:
            raise BudgetExceeded("deadline_exceeded")

    def reserve(
        self,
        kind: CallKind,
        *,
        task_id: str,
        tokens: int = 0,
        cost_usd: Decimal | None = None,
        retry: bool = False,
        semantic_repair: bool = False,
    ) -> Reservation:
        _count(tokens)
        if kind not in READ_KINDS | MODEL_KINDS or not task_id or not task_id.strip():
            raise ValueError("Invalid call identity")
        if type(retry) is not bool or type(semantic_repair) is not bool:
            raise ValueError("Retry flags must be booleans")
        if retry and kind not in READ_KINDS or semantic_repair and kind != "model":
            raise ValueError("Retry and semantic repair have separate counters")
        if cost_usd is None:
            if kind in MODEL_KINDS:
                raise BudgetExceeded("cost_unknown")
            cost_usd = Decimal(0)
        _money(cost_usd)
        with self._lock:
            self.check_time()
            if self._blocked and (self._blocked != "usage_unknown" or kind in MODEL_KINDS):
                raise BudgetExceeded(self._blocked)
            if sum(self._calls.values()) >= self._limits.calls:
                raise BudgetExceeded("call_limit")
            if kind in MODEL_KINDS and self._model_calls() >= self._limits.model_calls:
                raise BudgetExceeded("model_call_limit")
            if self._input + self._output + self._unknown_tokens + sum(
                r.tokens for r in self._pending.values()
            ) + tokens > (self._limits.tokens):
                raise BudgetExceeded("token_limit")
            if (
                self._cost
                + self._unknown_cost
                + sum((r.cost_usd for r in self._pending.values()), Decimal(0))
                + (cost_usd)
                > self._limits.cost_usd
            ):
                raise BudgetExceeded("cost_limit")
            if semantic_repair and self._repairs >= self._limits.semantic_repairs:
                raise BudgetExceeded("semantic_repair_limit")
            if retry and not self._reads[task_id]:
                raise BudgetExceeded("retry_without_initial_read")
            if retry and self._retries[task_id] >= self._limits.read_retries_per_task:
                raise BudgetExceeded("read_retry_limit")
            reservation = Reservation(uuid4(), kind, task_id, tokens, cost_usd)
            self._pending[reservation.id] = reservation
            self._calls[kind] += 1
            if kind in READ_KINDS:
                self._reads[task_id] += 1
            if retry:
                self._retries[task_id] += 1
            if semantic_repair:
                self._repairs += 1
            return reservation

    def settle(self, reservation: Reservation, usage: CallUsage):
        if not isinstance(usage, CallUsage):
            raise ValueError("Typed actual usage is required")
        with self._lock:
            self._take(reservation)
            self._input += usage.input_tokens
            self._output += usage.output_tokens
            self._cached += usage.cached_input_tokens
            self._cost += usage.cost_usd
            if usage.tokens > reservation.tokens or usage.cost_usd > reservation.cost_usd:
                self._blocked = "reservation_exceeded"
                raise BudgetExceeded(self._blocked)

    def abandon(self, reservation: Reservation):
        """Unknown actual usage cannot release a paid reservation as if it were free."""
        with self._lock:
            self._take(reservation)
            self._unknown_tokens += reservation.tokens
            self._unknown_cost += reservation.cost_usd
            if reservation.kind in MODEL_KINDS or reservation.tokens or reservation.cost_usd:
                self._usage_complete = False
                self._blocked = self._blocked or "usage_unknown"

    def _take(self, reservation):
        if (
            not isinstance(reservation, Reservation)
            or self._pending.get(reservation.id) is not reservation
        ):
            raise ValueError("Foreign, forged or already settled reservation")
        del self._pending[reservation.id]

    def _model_calls(self):
        return sum(self._calls[kind] for kind in MODEL_KINDS)

    def snapshot(self) -> BudgetSnapshot:
        with self._lock:
            return BudgetSnapshot(
                sum(self._calls.values()),
                self._model_calls(),
                tuple(sorted(self._calls.items())),
                self._input,
                self._output,
                self._cached,
                self._cost,
                self._unknown_tokens,
                self._unknown_cost,
                sum(r.tokens for r in self._pending.values()),
                sum((r.cost_usd for r in self._pending.values()), Decimal(0)),
                self._repairs,
                tuple(sorted(self._retries.items())),
                self._usage_complete and not self._pending,
                self._blocked,
            )
