"""Request-scoped server instructions shared by model transports."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import time


@dataclass
class ModelInstructionScope:
    instructions: str
    policy_id: str | None = None
    consumers: set[str] = field(default_factory=set)
    verified_answer: tuple[str, str, float, Callable[[], bool]] | None = None
    input_text_fingerprint: str | None = None
    binding_json: str | None = None
    verified_sources_json: str | None = None


_current: ContextVar[ModelInstructionScope | None] = ContextVar(
    "model_instruction_scope",
    default=None,
)


@contextmanager
def model_instruction_scope(
    instructions: str | None,
    *,
    policy_id: str | None = None,
    input_text_fingerprint: str | None = None,
    binding_json: str | None = None,
):
    scope = (
        ModelInstructionScope(
            instructions,
            policy_id,
            input_text_fingerprint=input_text_fingerprint,
            binding_json=binding_json,
        )
        if instructions is not None
        else None
    )
    token = _current.set(scope)
    try:
        yield scope
    finally:
        _current.reset(token)


def current_model_policy():
    scope = _current.get()
    return scope.policy_id if scope is not None else None


def model_scope_matches_text(input_text_fingerprint: str) -> bool:
    scope = _current.get()
    return scope is not None and scope.input_text_fingerprint == input_text_fingerprint


def record_verified_model_answer(
    answer: str,
    evidence: str,
    expires_at: float,
    still_valid,
    *,
    input_text_fingerprint: str,
    sources_json: str | None = None,
):
    scope = _current.get()
    if (
        scope is None
        or scope.input_text_fingerprint != input_text_fingerprint
        or expires_at <= time()
    ):
        raise ValueError("A verified answer requires a live request scope")
    scope.verified_answer = (answer, evidence, expires_at, still_valid)
    scope.verified_sources_json = sources_json


def current_model_scope():
    return _current.get()


def model_answer_is_verified(answer: str, evidence: str) -> bool:
    scope = _current.get()
    return bool(
        scope is not None
        and scope.verified_answer is not None
        and scope.verified_answer[:2] == (answer, evidence)
        and scope.verified_answer[2] > time()
        and scope.verified_answer[3]()
    )


def model_chat_messages(messages, *, consumer="chat_completions"):
    scope = _current.get()
    if scope is None:
        return messages
    scope.consumers.add(consumer)
    return [*messages, {"role": "system", "content": scope.instructions}]


def model_response_instructions(instructions: str):
    scope = _current.get()
    if scope is None:
        return instructions
    scope.consumers.add("responses")
    return instructions + "\n\n" + scope.instructions
