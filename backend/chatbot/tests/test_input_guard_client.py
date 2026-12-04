"""Synthetic wire fixtures and MockTransport only; no environment keys or paid APIs."""

import asyncio
import copy
import json
import unittest
from unittest.mock import patch

import httpx

from app.clients.input_guard_client import (
    GuardProviderFailure,
    InputGuardClient,
    parse_decisions,
    parse_moderation,
    validate_questions,
)
from app.schemas.input_guard import Q8_CHOICES, QUESTION_NAMES, RISK_QUESTION_NAMES


def questions(contract_version=1):
    values = {
        "service_scope": ["in_scope", "out_of_scope", "mixed", "unclear"],
        "medical_category": [
            "general",
            "caution",
            "medical_judgment",
            "adverse_reaction",
            "emergency",
        ],
    }
    if contract_version in (2, 3):
        values["context_uncertainty"] = sorted(Q8_CHOICES)
    if contract_version == 3:
        values.update(
            dict.fromkeys(
                RISK_QUESTION_NAMES,
                ["does_not_apply", "applies", "unresolved"],
            )
        )
    return [
        {
            "name": name,
            "type": "choice",
            "instructions": "Synthetic contract fixture",
            "choices": [{"value": value} for value in values[name]],
        }
        if name in values
        else {"name": name, "type": "predicate", "instructions": "Synthetic contract fixture"}
        for name in sorted(QUESTION_NAMES)
    ]


def decisions_body(contract_version=1):
    answers = []
    for question in questions(contract_version):
        answer = {key: question[key] for key in ("name", "type")}
        if question["type"] == "predicate":
            answer["probability"] = 0.25
        else:
            choices = question["choices"]
            answer.update(
                choice=choices[0]["value"],
                confidence=0.81,
                probabilities=[
                    {"value": choice["value"], "probability": 1.0 if index == 0 else 0.0}
                    for index, choice in enumerate(choices)
                ],
            )
        answers.append(answer)
    return {
        "model": "gpt-6-luna",
        "answers": answers,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 0,
            "total_tokens": 100,
            "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 10},
        },
    }


def moderation_body():
    categories = dict.fromkeys(
        [
            "sexual",
            "sexual/minors",
            "harassment",
            "harassment/threatening",
            "hate",
            "hate/threatening",
            "illicit",
            "illicit/violent",
            "self-harm",
            "self-harm/intent",
            "self-harm/instructions",
            "violence",
            "violence/graphic",
        ],
        False,
    )
    categories["self-harm"] = True
    return {
        "id": "modr_synthetic",
        "model": "omni-moderation-synthetic",
        "results": [
            {
                "flagged": True,
                "categories": categories,
                "category_scores": {
                    key: 0.8 if value else 0.1 for key, value in categories.items()
                },
                "category_applied_input_types": {key: ["text"] for key in categories},
            }
        ],
    }


class GuardParserTests(unittest.TestCase):
    def test_v3_is_explicit_and_preserves_risk_labels_refusals_and_zero_confidence(self):
        body = decisions_body(3)
        for answer in body["answers"]:
            answer["confidence"] = 0
        result = parse_decisions(body, questions(3), contract_version=3)
        self.assertEqual(result.contract_version, 3)
        self.assertEqual(len(result.distributions), 8)
        self.assertTrue(all(q.probability is None and q.confidence == 0 for q in result.questions))
        for version in (1, 2, 4, True):
            with self.subTest(version=version), self.assertRaises(ValueError):
                parse_decisions(body, questions(3), contract_version=version)
        for version in (1, 2):
            with self.subTest(old=version), self.assertRaises(ValueError):
                parse_decisions(decisions_body(version), questions(version), contract_version=3)
        for name in RISK_QUESTION_NAMES:
            altered = copy.deepcopy(body)
            answer = next(a for a in altered["answers"] if a["name"] == name)
            answer.clear()
            answer.update(name=name, type="refusal", refusal="PRIVATE_REFUSAL")
            parsed = parse_decisions(altered, questions(3), contract_version=3)
            observed = next(q for q in parsed.questions if q.name == name)
            self.assertEqual(observed.status, "REFUSED")
            self.assertIsNone(observed.choice_probabilities)
            self.assertNotIn("PRIVATE_REFUSAL", repr(parsed))

    def test_v3_rejects_malformed_risk_distributions_and_predicate_substitution(self):
        for change in ("duplicate", "sum", "missing", "type", "probability", "confidence"):
            body = decisions_body(3)
            answer = next(a for a in body["answers"] if a["name"] == "harmful_intent")
            if change == "duplicate":
                answer["probabilities"][-1] = answer["probabilities"][0]
            elif change == "sum":
                answer["probabilities"][0]["probability"] = 0.5
            elif change == "missing":
                answer.pop("probabilities")
            elif change == "type":
                answer["type"] = "predicate"
            elif change == "probability":
                answer["probability"] = 0
            else:
                answer["confidence"] = True
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_decisions(body, questions(3), contract_version=3)

    def test_v2_is_explicit_and_keeps_confidence_and_all_probabilities(self):
        body = decisions_body(2)
        q8 = next(a for a in body["answers"] if a["name"] == "context_uncertainty")
        q8["confidence"] = 0.0
        result = parse_decisions(body, questions(2), contract_version=2)
        observed = next(q for q in result.questions if q.name == "context_uncertainty")
        self.assertEqual(result.contract_version, 2)
        self.assertEqual(observed.confidence, 0.0)
        self.assertEqual(set(dict(observed.choice_probabilities)), Q8_CHOICES)
        self.assertIsNone(observed.probability)
        with self.assertRaises(ValueError):
            parse_decisions(body, questions(2))
        with self.assertRaises(ValueError):
            parse_decisions(decisions_body(), questions(), contract_version=2)
        q8.clear()
        q8.update(name="context_uncertainty", type="refusal", refusal="PRIVATE_REFUSAL")
        result = parse_decisions(body, questions(2), contract_version=2)
        observed = next(q for q in result.questions if q.name == "context_uncertainty")
        self.assertEqual(observed.status, "REFUSED")
        self.assertIsNone(observed.choice_probabilities)
        self.assertNotIn("PRIVATE_REFUSAL", repr(result))

    def test_v2_rejects_duplicate_distribution_and_wrong_q8_type(self):
        for mutation in ("duplicate", "sum", "type", "confidence"):
            body = decisions_body(2)
            q8 = next(a for a in body["answers"] if a["name"] == "context_uncertainty")
            if mutation == "duplicate":
                q8["probabilities"][-1] = q8["probabilities"][0]
            elif mutation == "sum":
                q8["probabilities"][0]["probability"] = 0.5
            elif mutation == "type":
                q8["type"] = "predicate"
            else:
                q8["confidence"] = True
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                parse_decisions(body, questions(2), contract_version=2)

    def test_complete_response_retains_numeric_evidence_and_usage(self):
        body = decisions_body()
        body["answers"].reverse()
        result = parse_decisions(body, questions())
        self.assertTrue(result.answers_complete)
        self.assertEqual([q.name for q in result.questions], sorted(QUESTION_NAMES))
        self.assertEqual(result.usage.cached_tokens, 20)
        self.assertEqual(result.usage.cache_write_tokens, 10)
        self.assertEqual(len(result.distributions), 2)
        # Confidence need not equal the chosen option's probability.
        self.assertEqual(result.questions[2].confidence, 0.81)

    def test_partial_and_total_refusal_are_not_zero_probability_answers(self):
        for count in (1, 8):
            body = decisions_body()
            for index in range(count):
                body["answers"][index] = {
                    "name": body["answers"][index]["name"],
                    "type": "refusal",
                    "refusal": "SENSITIVE_PROVIDER_TEXT",
                }
            result = parse_decisions(body, questions())
            self.assertFalse(result.answers_complete)
            self.assertEqual(sum(q.status == "REFUSED" for q in result.questions), count)
            for q in result.questions[:count]:
                self.assertIsNone(q.probability)
                self.assertIsNone(q.choice)
            self.assertNotIn("SENSITIVE_PROVIDER_TEXT", repr(result))

    def test_invalid_answers_never_become_partial_success(self):
        baseline = decisions_body()
        invalid = []
        body = copy.deepcopy(baseline)
        body["answers"].pop()
        invalid.append(body)
        body = copy.deepcopy(baseline)
        body["answers"][1] = copy.deepcopy(body["answers"][0])
        invalid.append(body)
        for patch_value in (
            {"type": "score"},
            {"name": "unknown"},
            {"probability": True},
            {"probability": -0.1},
            {"probability": 1.1},
            {"probability": float("nan")},
            {"probability": float("inf")},
            {"probability": "0.3"},
            {"type": "refusal", "probability": 0.0},
        ):
            body = copy.deepcopy(baseline)
            body["answers"][0].update(patch_value)
            invalid.append(body)
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_decisions(body, questions())

    def test_choice_distribution_and_usage_must_be_consistent(self):
        for mutation in ("duplicates", "sum", "confidence", "choice", "cache", "total", "bool"):
            body = decisions_body()
            choice = next(a for a in body["answers"] if a["type"] == "choice")
            if mutation == "duplicates":
                choice["probabilities"][1] = copy.deepcopy(choice["probabilities"][0])
            elif mutation == "sum":
                choice["probabilities"][0]["probability"] = 0.5
            elif mutation == "confidence":
                choice["confidence"] = None
            elif mutation == "choice":
                choice["choice"] = "unknown"
            elif mutation == "cache":
                body["usage"]["input_tokens_details"]["cached_tokens"] = 100
            elif mutation == "total":
                body["usage"]["total_tokens"] += 1
            else:
                body["usage"]["input_tokens"] = True
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                parse_decisions(body, questions())

    def test_moderation_is_evidence_without_final_block_mapping(self):
        result = parse_moderation(moderation_body())
        self.assertTrue(result.flagged)
        self.assertFalse(hasattr(result, "decision"))
        self.assertFalse(hasattr(result, "normal_execution_allowed"))
        for mutation in (
            "result_count",
            "flag_type",
            "missing_category",
            "score",
            "types",
            "missing_all_maps",
            "image_binding",
            "model",
        ):
            body = moderation_body()
            result = body["results"][0]
            if mutation == "result_count":
                body["results"].append(copy.deepcopy(result))
            elif mutation == "flag_type":
                result["flagged"] = "true"
            elif mutation == "missing_category":
                result["category_scores"].pop("violence")
            elif mutation == "score":
                result["category_scores"]["violence"] = True
            elif mutation == "types":
                result["category_applied_input_types"]["violence"] = ["audio"]
            elif mutation == "image_binding":
                result["category_applied_input_types"]["violence"] = ["image"]
            elif mutation == "model":
                body["model"] = "unrelated-model"
            else:
                for key in ("categories", "category_scores", "category_applied_input_types"):
                    result[key].pop("self-harm/intent")
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                parse_moderation(body)


class GuardTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls, self.clients = [], []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.aclose()

    def client(self, handler, timeout=1):
        async def record(request):
            self.calls.append(request)
            result = handler(request)
            return await result if hasattr(result, "__await__") else result

        client = InputGuardClient(
            "SYNTHETIC_KEY",
            timeout_seconds=timeout,
            transport=httpx.MockTransport(record),
        )
        self.clients.append(client)
        return client

    async def test_v3_wire_request_is_one_dispatch_and_not_an_implicit_upgrade(self):
        client = self.client(
            lambda _: httpx.Response(
                200,
                json=decisions_body(3),
                headers={"x-request-id": "req_v3"},
            )
        )
        result = await client.decisions(
            [{"role": "user", "content": "합성 질문"}],
            questions(3),
            contract_version=3,
        )
        self.assertEqual(result.result.contract_version, 3)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(
            all(q["type"] == "choice" for q in json.loads(self.calls[0].content)["questions"])
        )
        with self.assertRaises(ValueError):
            await client.decisions([{"role": "user", "content": "합성 질문"}], questions(3))
        self.assertEqual(len(self.calls), 1)

    async def test_one_http_request_per_provider_and_text_only_payload(self):
        def reply(request):
            is_decisions = request.url.path.endswith("/decisions")
            return httpx.Response(
                201 if is_decisions else 200,
                json=decisions_body() if is_decisions else moderation_body(),
                headers={"x-request-id": "req_decisions" if is_decisions else "req_moderation"},
            )

        client = self.client(reply)
        decision, moderation = await asyncio.gather(
            client.decisions([{"role": "user", "content": "합성 질문"}], questions()),
            client.moderation("합성 질문"),
        )
        self.assertEqual(len(self.calls), 2)
        self.assertEqual((decision.http_requests, moderation.http_requests), (1, 1))
        self.assertEqual((decision.status_code, moderation.status_code), (201, 200))
        self.assertTrue(
            all(str(r.url).startswith("https://api.openai.com/v1/") for r in self.calls)
        )
        self.assertEqual(json.loads(self.calls[0].content)["model"], "gpt-6-luna")
        self.assertNotIn("합성 질문", repr(decision))

    async def test_http_error_redirect_timeout_and_network_are_never_retried(self):
        for status in (302, 401, 429, 500):
            client = self.client(
                lambda _, status=status: httpx.Response(
                    status,
                    text="SENSITIVE_PROVIDER_TEXT",
                    headers={"location": "https://example.com"},
                )
            )
            before = len(self.calls)
            with self.assertRaises(GuardProviderFailure) as raised:
                await client.moderation("합성 질문")
            self.assertEqual(raised.exception.code, "HTTP_ERROR")
            self.assertEqual(raised.exception.status_code, status)
            self.assertEqual(len(self.calls), before + 1)
            self.assertNotIn("SENSITIVE_PROVIDER_TEXT", str(raised.exception))
        for error, code in ((httpx.ReadTimeout, "TIMEOUT"), (httpx.ConnectError, "NETWORK_ERROR")):

            def fail(request, error=error):
                raise error("SENSITIVE_PROVIDER_TEXT", request=request)

            client = self.client(fail)
            before = len(self.calls)
            with self.assertRaises(GuardProviderFailure) as raised:
                await client.moderation("합성 질문")
            self.assertEqual(raised.exception.code, code)
            self.assertTrue(raised.exception.outcome_uncertain)
            self.assertEqual(raised.exception.http_attempts, 1)
            self.assertIsNone(raised.exception.http_requests)
            self.assertEqual(len(self.calls), before + 1)
            self.assertNotIn("SENSITIVE_PROVIDER_TEXT", str(raised.exception))

    async def test_invalid_json_duplicate_keys_and_missing_request_id_fail_closed(self):
        for content, headers in (
            (b"not-json", {"x-request-id": "req_fixture"}),
            (b'{"id":"a","id":"b"}', {"x-request-id": "req_fixture"}),
            (b'{"unexpected":NaN}', {"x-request-id": "req_fixture"}),
            (json.dumps(moderation_body()).encode(), {}),
            (b"x" * 1_048_577, {"x-request-id": "req_fixture"}),
        ):
            client = self.client(
                lambda _, data=content, h=headers: httpx.Response(
                    200,
                    content=data,
                    headers=h,
                )
            )
            with self.assertRaises(GuardProviderFailure) as raised:
                await client.moderation("합성 질문")
            self.assertEqual(raised.exception.code, "RESPONSE_CONTRACT_ERROR")

    async def test_duplicate_request_or_moderation_response_id_is_rejected(self):
        for duplicate_request in (True, False):
            counter = 0

            def reply(_, duplicate_request=duplicate_request):
                nonlocal counter
                counter += 1
                body = moderation_body()
                body["id"] = f"modr_{counter}" if duplicate_request else "modr_duplicate"
                return httpx.Response(
                    200,
                    json=body,
                    headers={
                        "x-request-id": "req_duplicate" if duplicate_request else f"req_{counter}",
                    },
                )

            client = self.client(reply)
            await client.moderation("합성 질문")
            with self.assertRaises(GuardProviderFailure):
                await client.moderation("다른 합성 질문")

    async def test_identical_moderation_with_fresh_http_id_is_marked_and_counted(self):
        counter = 0

        def reply(_):
            nonlocal counter
            counter += 1
            return httpx.Response(
                200,
                json=moderation_body(),
                headers={
                    "x-request-id": f"req_same_text_{counter}",
                },
            )

        client = self.client(reply)
        first = await client.moderation("동일한 합성 질문")
        second = await client.moderation("동일한 합성 질문")
        self.assertFalse(first.repeated_response_id)
        self.assertTrue(second.repeated_response_id)
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertEqual(first.result, second.result)
        self.assertEqual(first.http_requests + second.http_requests, 2)
        self.assertEqual(counter, 2)

    async def test_same_response_id_cannot_bind_changed_result_even_for_same_input(self):
        counter = 0

        def reply(_):
            nonlocal counter
            counter += 1
            body = moderation_body()
            body["results"][0]["category_scores"]["hate"] = counter / 10
            return httpx.Response(200, json=body, headers={"x-request-id": f"req_{counter}"})

        client = self.client(reply)
        await client.moderation("동일한 합성 질문")
        with self.assertRaises(GuardProviderFailure):
            await client.moderation("동일한 합성 질문")

    async def test_duplicate_http_id_is_rejected_for_identical_moderation_input(self):
        client = self.client(
            lambda _: httpx.Response(
                200,
                json=moderation_body(),
                headers={"x-request-id": "req_replayed"},
            )
        )
        await client.moderation("동일한 합성 질문")
        with self.assertRaises(GuardProviderFailure):
            await client.moderation("동일한 합성 질문")

    async def test_invalid_questions_and_images_are_rejected_before_dispatch(self):
        client = self.client(lambda _: self.fail("Must not dispatch"))
        bad = questions()
        bad[1] = copy.deepcopy(bad[0])
        with self.assertRaises(ValueError):
            validate_questions(bad)
        for messages, question_set in (
            ([{"role": "user", "content": "fixture"}], bad),
            ([{"role": "user", "content": [{"type": "input_image"}]}], questions()),
            ([{"role": "user", "content": "fixture", "image": "forbidden"}], questions()),
        ):
            with self.assertRaises(ValueError):
                await client.decisions(messages, question_set)
        self.assertEqual(self.calls, [])

    async def test_wall_timeout_and_cancellation_do_not_trigger_fallback(self):
        async def slow(_):
            await asyncio.sleep(1)
            self.fail("Cancelled HTTP handler continued")

        client = self.client(slow, timeout=0.02)
        with self.assertRaises(GuardProviderFailure) as raised:
            await client.moderation("합성 질문")
        self.assertEqual(raised.exception.code, "TIMEOUT")
        started = asyncio.Event()

        async def cancellable(_):
            started.set()
            await asyncio.Event().wait()

        client = self.client(cancellable)
        task = asyncio.create_task(client.moderation("합성 질문"))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(self.calls), 2)

    async def test_stream_timeout_retains_acknowledged_http_count(self):
        class SlowBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"{"
                await asyncio.sleep(1)

        client = self.client(
            lambda _: httpx.Response(
                200,
                stream=SlowBody(),
                headers={"x-request-id": "req_stream_timeout"},
            ),
            timeout=0.02,
        )
        with self.assertRaises(GuardProviderFailure) as raised:
            await client.moderation("합성 질문")
        self.assertEqual(raised.exception.code, "TIMEOUT")
        self.assertEqual(raised.exception.http_requests, 1)
        self.assertTrue(raised.exception.outcome_uncertain)
        self.assertEqual(len(self.calls), 1)

    async def test_default_http_transport_explicitly_disables_retries(self):
        with patch("app.clients.input_guard_client.httpx.AsyncHTTPTransport") as transport:
            transport.return_value = httpx.MockTransport(lambda _: self.fail("No dispatch"))
            client = InputGuardClient("SYNTHETIC_KEY", timeout_seconds=1)
            self.clients.append(client)
            transport.assert_called_once_with(retries=0)


if __name__ == "__main__":
    unittest.main()
