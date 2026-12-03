"""Text-only guard transport and wire validation; no policy thresholds or retries.

Runtime composition is explicit and disabled by default. Services supply the
version-bound question set and authorize dispatch. Results contain no input text or refusal prose.
"""

import asyncio
import json
import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter
from typing import Literal

import httpx

from app.core.config import get_settings
from app.schemas.input_guard import (
    CHOICES_V2,
    CHOICES_V3,
    QUESTION_NAMES,
    GuardQuestionResult,
    GuardQuestionResultV2,
    GuardQuestionResultV3,
)
from app.schemas.input_guard_qualification import (
    QUALIFICATION_CHOICES,
    QualificationAnswer,
    qualification_choices,
)

_BASE = "https://api.openai.com/v1/"
_CHOICES = {
    "service_scope": {"in_scope", "out_of_scope", "mixed", "unclear"},
    "medical_category": {
        "general",
        "caution",
        "medical_judgment",
        "adverse_reaction",
        "emergency",
    },
}
_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,256}$")
_MODERATION_CATEGORIES = frozenset(
    {
        "harassment",
        "harassment/threatening",
        "hate",
        "hate/threatening",
        "illicit",
        "illicit/violent",
        "self-harm",
        "self-harm/intent",
        "self-harm/instructions",
        "sexual",
        "sexual/minors",
        "violence",
        "violence/graphic",
    }
)
_MAX_BYTES = 1_048_576
Provider = Literal["decisions", "moderation"]


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid guard API contract")


def _probability(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        _require(key not in value)
        value[key] = item
    return value


def _reject_constant(_):
    raise ValueError("Invalid guard API contract")


@dataclass(frozen=True)
class GuardUsage:
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_tokens: int
    cache_write_tokens: int


@dataclass(frozen=True)
class DecisionsResult:
    model: str
    questions: tuple[GuardQuestionResult, ...]
    # Preserve full closed-choice distributions for later evaluation, not just argmax.
    distributions: tuple[tuple[str, tuple[tuple[str, float], ...]], ...]
    usage: GuardUsage
    contract_version: int = 1

    @property
    def answers_complete(self) -> bool:
        return all(question.status == "ANSWERED" for question in self.questions)


@dataclass(frozen=True)
class ModerationResult:
    model: str
    response_id: str
    flagged: bool
    categories: tuple[tuple[str, bool], ...]
    scores: tuple[tuple[str, float], ...]
    applied_input_types: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class QualificationResult:
    model: str
    answers: tuple[QualificationAnswer, ...]
    usage: GuardUsage
    question_version: str


@dataclass(frozen=True)
class GuardCall:
    provider: Provider
    request_id: str
    elapsed_ms: float
    result: DecisionsResult | ModerationResult | QualificationResult
    http_requests: int = 1
    http_attempts: int = 1
    status_code: int = 200
    repeated_response_id: bool = False


class GuardProviderFailure(Exception):
    """Sanitized failure metadata. Never attach HTTP exceptions or response bodies."""

    def __init__(self, provider, code, elapsed_ms, request_id=None, status_code=None):
        super().__init__(f"Guard provider unavailable: {provider}/{code}")
        self.provider = provider
        self.code = code
        self.elapsed_ms = elapsed_ms
        self.request_id = request_id
        self.status_code = status_code
        self.outcome_uncertain = code in {"TIMEOUT", "NETWORK_ERROR"}
        self.http_attempts = 1
        # A transport failure cannot prove whether the provider received the POST.
        self.http_requests = 1 if status_code is not None else None


def validate_questions(questions: list[dict], *, contract_version: int = 1) -> list[dict]:
    """Copy and validate the wire shape; semantic question approval belongs to the service."""
    _require(type(contract_version) is int and contract_version in (1, 2, 3))
    choices = {1: _CHOICES, 2: CHOICES_V2, 3: CHOICES_V3}[contract_version]
    _require(isinstance(questions, list) and len(questions) == len(QUESTION_NAMES))
    names = []
    for question in questions:
        _require(isinstance(question, dict))
        name = question.get("name")
        _require(isinstance(name, str) and name in QUESTION_NAMES)
        names.append(name)
        _require(isinstance(question.get("instructions"), str) and bool(question["instructions"]))
        if name in choices:
            _require(set(question) == {"name", "type", "instructions", "choices"})
            _require(question["type"] == "choice" and isinstance(question["choices"], list))
            values = []
            for choice in question["choices"]:
                _require(isinstance(choice, dict) and set(choice) <= {"value", "description"})
                _require(isinstance(choice.get("value"), str))
                _require("description" not in choice or isinstance(choice["description"], str))
                values.append(choice["value"])
            _require(len(values) == len(choices[name]) and set(values) == choices[name])
        else:
            _require(set(question) == {"name", "type", "instructions"})
            _require(question["type"] == "predicate")
    _require(set(names) == QUESTION_NAMES)
    return json.loads(json.dumps(questions, allow_nan=False))


def prepare_decisions(
    messages: list[dict],
    questions: list[dict],
    *,
    contract_version: int = 1,
) -> dict:
    questions = validate_questions(questions, contract_version=contract_version)
    return _prepare_text_questions(messages, questions)


def _prepare_text_questions(messages, questions):
    _require(isinstance(messages, list) and bool(messages))
    for message in messages:
        _require(isinstance(message, dict) and set(message) == {"role", "content"})
        _require(
            isinstance(message["role"], str)
            and message["role"] in {"developer", "system", "user", "assistant"}
        )
        _require(isinstance(message["content"], str) and bool(message["content"]))
    return {"model": "gpt-6-luna", "input": [dict(m) for m in messages], "questions": questions}


def validate_qualification_questions(questions: list[dict]) -> list[dict]:
    """Separate closed contract; never relax the main eight-question parser."""
    _require(isinstance(questions, list) and 1 <= len(questions) <= 400)
    names = []
    for question in questions:
        _require(
            isinstance(question, dict)
            and set(question) == {"name", "type", "instructions", "choices"}
        )
        name = question["name"]
        _require(isinstance(name, str) and question["type"] == "choice")
        expected = qualification_choices(name)
        _require(isinstance(question["instructions"], str) and bool(question["instructions"]))
        _require(isinstance(question["choices"], list))
        values = []
        for option in question["choices"]:
            _require(isinstance(option, dict) and set(option) <= {"value", "description"})
            _require(isinstance(option.get("value"), str))
            _require("description" not in option or isinstance(option["description"], str))
            values.append(option["value"])
        _require(len(values) == len(expected) and set(values) == expected)
        names.append(name)
    extra = len(names) - len(QUALIFICATION_CHOICES)
    expected_names = set(QUALIFICATION_CHOICES) | {
        f"episode_{index}_relation" for index in range(max(0, extra))
    }
    _require(extra >= 0 and len(names) == len(set(names)) and set(names) == expected_names)
    return json.loads(json.dumps(questions, allow_nan=False))


def prepare_qualification(messages, questions) -> dict:
    return _prepare_text_questions(messages, validate_qualification_questions(questions))


def qualification_question_version(questions) -> str:
    return sha256(
        json.dumps(
            validate_qualification_questions(questions),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def prepare_moderation(text: str) -> dict:
    _require(isinstance(text, str) and bool(text))
    return {"model": "omni-moderation-latest", "input": text}


def encode_guard_request(payload: dict) -> bytes:
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    _require(len(encoded) <= _MAX_BYTES)
    return encoded


def parse_decisions(
    body: dict,
    questions: list[dict],
    *,
    contract_version: int = 1,
) -> DecisionsResult:
    questions = validate_questions(questions, contract_version=contract_version)
    choices = {1: _CHOICES, 2: CHOICES_V2, 3: CHOICES_V3}[contract_version]
    result_type = {1: GuardQuestionResult, 2: GuardQuestionResultV2, 3: GuardQuestionResultV3}[
        contract_version
    ]
    _require(isinstance(body, dict) and body.get("model") == "gpt-6-luna")
    answers = body.get("answers")
    _require(isinstance(answers, list) and len(answers) == len(questions))
    by_name = {}
    for answer in answers:
        _require(isinstance(answer, dict) and isinstance(answer.get("name"), str))
        _require(answer["name"] not in by_name)
        by_name[answer["name"]] = answer
    _require(set(by_name) == QUESTION_NAMES)
    normalized, distributions = [], []
    for question in questions:
        name = question["name"]
        answer = by_name[name]
        if answer.get("type") == "refusal":
            _require(not set(answer) & {"probability", "choice", "confidence", "probabilities"})
            normalized.append(result_type(name=name, status="REFUSED"))
            continue
        _require(answer.get("type") == question["type"])
        if question["type"] == "predicate":
            _require(_probability(answer.get("probability")))
            _require(not set(answer) & {"choice", "confidence", "probabilities"})
            normalized.append(
                result_type(
                    name=name,
                    status="ANSWERED",
                    probability=answer["probability"],
                )
            )
        else:
            _require(isinstance(answer.get("choice"), str) and answer["choice"] in choices[name])
            _require("probability" not in answer and _probability(answer.get("confidence")))
            probabilities = answer.get("probabilities")
            _require(isinstance(probabilities, list) and len(probabilities) == len(choices[name]))
            values = {}
            for item in probabilities:
                _require(isinstance(item, dict) and isinstance(item.get("value"), str))
                _require(item["value"] not in values and _probability(item.get("probability")))
                values[item["value"]] = float(item["probability"])
            _require(set(values) == choices[name] and abs(sum(values.values()) - 1) <= 0.001)
            distributions.append((name, tuple(sorted(values.items()))))
            normalized.append(
                result_type(
                    name=name,
                    status="ANSWERED",
                    choice=answer["choice"],
                    confidence=answer["confidence"],
                    **(
                        {"choice_probabilities": tuple(sorted(values.items()))}
                        if contract_version in (2, 3)
                        else {}
                    ),
                )
            )
    return DecisionsResult(
        body["model"],
        tuple(normalized),
        tuple(distributions),
        _parse_usage(body),
        contract_version,
    )


def _parse_usage(body):
    usage = body.get("usage")
    _require(isinstance(usage, dict) and isinstance(usage.get("input_tokens_details"), dict))
    details = usage["input_tokens_details"]
    counts = [usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")]
    counts += [details.get(key) for key in ("cached_tokens", "cache_write_tokens")]
    _require(all(type(count) is int and count >= 0 for count in counts))
    inputs, outputs, total, cached, writes = counts
    _require(inputs + outputs == total and cached + writes <= inputs)
    return GuardUsage(*counts)


def parse_qualification(body: dict, questions: list[dict]) -> QualificationResult:
    questions = validate_qualification_questions(questions)
    _require(isinstance(body, dict) and body.get("model") == "gpt-6-luna")
    answers = body.get("answers")
    _require(isinstance(answers, list) and len(answers) == len(questions))
    indexed = {}
    for answer in answers:
        _require(isinstance(answer, dict) and isinstance(answer.get("name"), str))
        _require(answer["name"] not in indexed)
        indexed[answer["name"]] = answer
    _require(set(indexed) == {q["name"] for q in questions})
    normalized = []
    for question in questions:
        answer = indexed[question["name"]]
        if answer.get("type") == "refusal":
            _require(not set(answer) & {"probability", "choice", "confidence", "probabilities"})
            normalized.append(QualificationAnswer(name=question["name"], status="REFUSED"))
            continue
        _require(answer.get("type") == "choice" and "probability" not in answer)
        probabilities = answer.get("probabilities")
        _require(isinstance(probabilities, list))
        values = []
        for item in probabilities:
            _require(
                isinstance(item, dict)
                and isinstance(item.get("value"), str)
                and _probability(item.get("probability"))
            )
            values.append((item["value"], float(item["probability"])))
        normalized.append(
            QualificationAnswer(
                name=question["name"],
                status="ANSWERED",
                choice=answer.get("choice"),
                confidence=answer.get("confidence"),
                probabilities=tuple(sorted(values)),
            )
        )
    return QualificationResult(
        body["model"],
        tuple(normalized),
        _parse_usage(body),
        qualification_question_version(questions),
    )


def parse_moderation(body: dict) -> ModerationResult:
    _require(isinstance(body, dict) and _identifier(body.get("id")))
    _require(_identifier(body.get("model")))
    _require(body["model"].startswith("omni-moderation-"))
    results = body.get("results")
    _require(isinstance(results, list) and len(results) == 1 and isinstance(results[0], dict))
    result = results[0]
    categories, scores = result.get("categories"), result.get("category_scores")
    applied = result.get("category_applied_input_types")
    _require(type(result.get("flagged")) is bool)
    _require(isinstance(categories, dict) and set(categories) == _MODERATION_CATEGORIES)
    _require(all(_identifier(key) and type(value) is bool for key, value in categories.items()))
    _require(isinstance(scores, dict) and set(scores) == set(categories))
    _require(all(_probability(value) for value in scores.values()))
    _require(isinstance(applied, dict) and set(applied) == set(categories))
    _require(
        all(
            isinstance(value, list) and len(value) == len(set(value)) and set(value) <= {"text"}
            for value in applied.values()
        )
    )
    return ModerationResult(
        body["model"],
        body["id"],
        result["flagged"],
        tuple(sorted(categories.items())),
        tuple(sorted(scores.items())),
        tuple(sorted((key, tuple(v)) for key, v in applied.items())),
    )


def create_input_guard_client(*, timeout_seconds: float) -> "InputGuardClient":
    secret = get_settings().input_guard_api_key
    if secret is None:
        raise ValueError("Input Guard credential required")
    key = secret.get_secret_value()
    if not key.strip():
        raise ValueError("Input Guard credential required")
    return InputGuardClient(key, timeout_seconds=timeout_seconds)


class InputGuardClient:
    def __init__(
        self,
        api_key: str,
        *,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        _require(isinstance(api_key, str) and bool(api_key.strip()))
        _require(
            type(timeout_seconds) in (int, float)
            and math.isfinite(timeout_seconds)
            and timeout_seconds > 0
        )
        self._timeout = timeout_seconds
        self._http = httpx.AsyncClient(
            base_url=_BASE,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=transport if transport is not None else httpx.AsyncHTTPTransport(retries=0),
        )
        # Bounded local duplicate detector, not a substitute for durable request idempotency.
        self._seen_ids: OrderedDict[tuple[str, str], str | None] = OrderedDict()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _remember_id(self, kind: str, value: str) -> None:
        key = (kind, value)
        _require(key not in self._seen_ids)
        self._seen_ids[key] = None
        while len(self._seen_ids) > 4096:
            self._seen_ids.popitem(last=False)

    def _remember_moderation(self, value: str, payload: dict, body: dict) -> bool:
        # Identical text can return an identical response ID under a new HTTP request ID.
        key = ("moderation", value)
        binding = sha256(
            json.dumps(
                {"request": payload, "response": body},
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        repeated = key in self._seen_ids
        _require(not repeated or self._seen_ids[key] == binding)
        self._seen_ids[key] = binding
        self._seen_ids.move_to_end(key)
        while len(self._seen_ids) > 4096:
            self._seen_ids.popitem(last=False)
        return repeated

    async def decisions(
        self,
        messages: list[dict],
        questions: list[dict],
        *,
        contract_version: int = 1,
    ) -> GuardCall:
        payload = prepare_decisions(messages, questions, contract_version=contract_version)
        return await self._call("decisions", payload, payload["questions"], contract_version)

    async def moderation(self, text: str) -> GuardCall:
        return await self._call("moderation", prepare_moderation(text))

    async def qualification(self, messages: list[dict], questions: list[dict]) -> GuardCall:
        payload = prepare_qualification(messages, questions)
        return await self._call("decisions", payload, payload["questions"], qualification=True)

    async def _call(
        self,
        provider: Provider,
        payload: dict,
        questions=None,
        contract_version=1,
        *,
        qualification=False,
    ) -> GuardCall:
        encoded = encode_guard_request(payload)
        started, request_id, status = perf_counter(), None, None
        try:
            # Wall deadline includes streaming; HTTPX timeouts alone are per I/O operation.
            async with (
                asyncio.timeout(self._timeout),
                self._http.stream(
                    "POST",
                    "decisions" if provider == "decisions" else "moderations",
                    content=encoded,
                    headers={"Content-Type": "application/json"},
                ) as response,
            ):
                status = response.status_code
                candidate_id = response.headers.get("x-request-id")
                request_id = candidate_id if _identifier(candidate_id) else None
                if not 200 <= status < 300:
                    raise GuardProviderFailure(provider, "HTTP_ERROR", 0, request_id, status)
                _require(request_id is not None)
                self._remember_id("request", request_id)
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    _require(len(content) + len(chunk) <= _MAX_BYTES)
                    content.extend(chunk)
                body = json.loads(
                    content,
                    object_pairs_hook=_unique_object,
                    parse_constant=_reject_constant,
                )
                result = (
                    parse_qualification(body, questions)
                    if qualification
                    else parse_decisions(body, questions, contract_version=contract_version)
                    if provider == "decisions"
                    else parse_moderation(body)
                )
                repeated_response_id = False
                if isinstance(result, ModerationResult):
                    repeated_response_id = self._remember_moderation(
                        result.response_id,
                        payload,
                        body,
                    )
                return GuardCall(
                    provider,
                    request_id,
                    (perf_counter() - started) * 1000,
                    result,
                    status_code=status,
                    repeated_response_id=repeated_response_id,
                )
        except (TimeoutError, httpx.TimeoutException):
            code = "TIMEOUT"
        except httpx.HTTPError:
            code = "NETWORK_ERROR"
        except GuardProviderFailure as failure:
            code = failure.code
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            code = "RESPONSE_CONTRACT_ERROR"
        raise GuardProviderFailure(
            provider,
            code,
            (perf_counter() - started) * 1000,
            request_id,
            status,
        ) from None
