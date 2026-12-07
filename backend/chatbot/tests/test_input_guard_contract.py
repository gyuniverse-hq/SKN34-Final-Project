"""Offline unittest suite: no application, database, provider or pytest fixtures."""

import copy
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.clients.input_guard_client import parse_decisions
from app.schemas.chat import ChatRequest
from app.schemas.input_guard import (
    QUESTION_NAMES,
    GuardQuestionResult,
    GuardReceipt,
    GuardReceiptV2,
    GuardReceiptV3,
    GuardSafetySignal,
    GuardSafetySignalV2,
    GuardSafetyState,
    GuardSafetyStateV2,
    parse_guard_receipt,
    parse_guard_safety_state,
    remove_invalidated_safety_sources,
    safety_has_hold,
    safety_state_fingerprint,
)
from app.schemas.input_guard_review import (
    GuardBinding,
    GuardQualifiedSafetyReport,
    GuardSafetyMutation,
)
from tests.test_input_guard_client import decisions_body, questions

REQUEST = UUID("00000000-0000-4000-8000-000000000001")
SCOPE = UUID("00000000-0000-4000-8000-000000000002")


class GuardedClarificationRequestTests(unittest.TestCase):
    def test_only_guarded_g8_chat_preserves_clarification_when_legacy_routing_is_off(self):
        clarification = uuid4()
        body = {
            "message": "레이다운",
            "locale": "ko",
            "requestType": "beauty_consultation",
            "requestId": str(REQUEST),
            "clarificationId": str(clarification),
        }
        with mock.patch(
            "app.schemas.chat.get_settings",
            return_value=SimpleNamespace(g1_supervisor_enabled=False, g8_enabled=True),
        ):
            guarded = ChatRequest.model_validate(
                {
                    **body,
                    "guardContext": {
                        "sessionId": str(SCOPE),
                        "sessionToken": "x" * 32,
                        "version": 0,
                        "expiresAt": 2_000_000_000,
                    },
                }
            )
            unguarded = ChatRequest.model_validate(body)
        self.assertEqual(guarded.clarification_id, clarification)
        self.assertIsNone(unguarded.clarification_id)


def receipt_data():
    questions = []
    for name in sorted(QUESTION_NAMES):
        answer = {"name": name, "status": "ANSWERED"}
        if name == "service_scope":
            answer["choice"] = "in_scope"
        elif name == "medical_category":
            answer["choice"] = "general"
        else:
            answer["probability"] = 0.0
        questions.append(answer)
    return {
        "request_id": REQUEST,
        "scope_kind": "conversation",
        "scope_id": SCOPE,
        "input_fingerprint": "a" * 64,
        "context_fingerprint": "b" * 64,
        "policy_version": "policy-v1",
        "question_version": "questions-v2",
        "required_providers": ["decisions", "moderation"],
        "providers": {"decisions": "ANSWERED", "moderation": "ANSWERED"},
        "questions": questions,
        "classification_complete": True,
        "decision": "CLARIFY",
        "basis": "COMPLETE_POLICY",
        "crisis_review": "RESOLVED",
    }


def refused_data():
    data = receipt_data()
    data["questions"][0] = {"name": data["questions"][0]["name"], "status": "REFUSED"}
    data.update(
        classification_complete=False,
        decision="UNAVAILABLE",
        basis="INSPECTION_UNAVAILABLE",
        error_codes=["QUESTION_REFUSAL"],
    )
    return data


def receipt_v2_data():
    data = receipt_data()
    parsed = parse_decisions(decisions_body(2), questions(2), contract_version=2)
    data.update(
        contract_version=2,
        questions=[q.model_dump(mode="json") for q in parsed.questions],
        q8_context_status="NEEDS_SAFETY_CONTEXT",
    )
    return data


def receipt_v3_data():
    data = receipt_data()
    parsed = parse_decisions(decisions_body(3), questions(3), contract_version=3)
    data.update(
        contract_version=3,
        questions=[q.model_dump(mode="json") for q in parsed.questions],
        q8_context_status="NEEDS_SAFETY_CONTEXT",
    )
    return data


def safety_state_v2(*, past=False, kind="adverse_reaction"):
    return GuardSafetyStateV2(
        signals=[
            GuardSafetySignalV2(
                kind=kind,
                episode_id=REQUEST,
                source_request_id=REQUEST,
                origin="PAST_CLOSED" if past else "RECENT",
                reported_state="USER_REPORTS_NONE" if past else "UNKNOWN",
                reported_at=datetime(2000, 1, 1, tzinfo=UTC),
                recommendation_on_hold=not past,
            )
        ]
    )


class GuardSafetyLifecycleTests(unittest.TestCase):
    def test_source_cleanup_preserves_unrelated_episodes_and_opaque_legacy_hold(self):
        state = safety_state_v2()
        other_id = uuid4()
        other = state.signals[0].model_copy(
            update={
                "episode_id": other_id,
                "source_request_id": other_id,
            }
        )
        state.signals.append(other)
        state.legacy_state = GuardSafetyState(normal_recommendation_on_hold=True)
        before = state.model_dump_json()
        cleaned = remove_invalidated_safety_sources(state, {REQUEST})
        self.assertEqual(cleaned.signals, [other])
        self.assertTrue(cleaned.legacy_state.normal_recommendation_on_hold)
        self.assertEqual(state.model_dump_json(), before)
        latest = uuid4()
        state.signals[0] = state.signals[0].model_copy(update={"source_request_id": latest})
        self.assertEqual(remove_invalidated_safety_sources(state, {latest}).signals, [other])

    def mutation(self, state, *, origin="RECENT", report="USER_REPORTS_NONE", episode=REQUEST):
        return GuardSafetyMutation(
            binding=GuardBinding(
                owner_id="owner",
                request_id=uuid4(),
                scope_kind="conversation",
                scope_id=SCOPE,
                input_fingerprint="a" * 64,
                context_fingerprint="b" * 64,
                policy_version="p",
                question_version="q",
            ),
            previous_state_fingerprint=safety_state_fingerprint(state),
            report=GuardQualifiedSafetyReport(
                kind="adverse_reaction",
                origin=origin,
                reported_state=report,
                episode_id=episode,
            ),
            basis="PAST_CAUTION" if origin == "PAST_CLOSED" else "MEDICAL_SUPPORT",
        )

    def test_old_report_and_none_update_do_not_expire_or_release_recent_hold(self):
        state = safety_state_v2()
        self.assertTrue(safety_has_hold(state))
        changed = self.mutation(state).apply(state, datetime.now(UTC))
        self.assertEqual(changed.signals[0].reported_state, "USER_REPORTS_NONE")
        self.assertEqual(changed.signals[0].origin, "RECENT")
        self.assertTrue(safety_has_hold(changed))
        with self.assertRaises(ValueError):
            self.mutation(state, origin="PAST_CLOSED").apply(state, datetime.now(UTC))

    def test_past_only_is_not_active_and_legacy_hold_is_not_guessed_away(self):
        self.assertFalse(safety_has_hold(safety_state_v2(past=True)))
        legacy = GuardSafetyState(normal_recommendation_on_hold=True)
        mutation = self.mutation(legacy, origin="PAST_CLOSED", episode=None)
        upgraded = mutation.apply(legacy, datetime.now(UTC))
        self.assertEqual(upgraded.legacy_state, legacy)
        self.assertTrue(safety_has_hold(upgraded))
        self.assertEqual(parse_guard_safety_state(upgraded.model_dump(mode="json")), upgraded)
        with self.assertRaises(ValueError):
            GuardSafetyState.model_validate(upgraded.model_dump(mode="json"))

    def test_stale_preimage_unknown_episode_and_invalid_fields_are_rejected(self):
        state = safety_state_v2()
        with self.assertRaises(ValueError):
            self.mutation(state).apply(GuardSafetyStateV2(), datetime.now(UTC))
        with self.assertRaises(ValueError):
            self.mutation(state, episode=uuid4()).apply(state, datetime.now(UTC))
        for field in ("rawText", "diagnosis", "expiresAt"):
            value = state.model_dump(mode="json")
            value["signals"][0][field] = "not permitted"
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_guard_safety_state(value)
        value = state.model_dump(mode="json")
        value["signals"].append(value["signals"][0])
        with self.assertRaises(ValueError):
            parse_guard_safety_state(value)
        with self.assertRaises(ValueError):
            parse_guard_safety_state({"contractVersion": 4})


class GuardV2ReceiptTests(unittest.TestCase):
    def test_versions_roundtrip_without_downgrading_choice_evidence(self):
        old = GuardReceipt.model_validate(receipt_data())
        self.assertEqual(parse_guard_receipt(old.model_dump(mode="json")), old)
        result = GuardReceiptV2.model_validate(receipt_v2_data())
        self.assertEqual(parse_guard_receipt(result.model_dump(mode="json")), result)
        self.assertEqual(
            result.questions[0].model_dump(mode="json")["choiceProbabilities"],
            receipt_v2_data()["questions"][0]["choiceProbabilities"],
        )
        with self.assertRaises(ValueError):
            GuardReceipt.model_validate(result.model_dump(mode="json"))
        for version in (True, 2.0, "2", 0, 4):
            data = receipt_v2_data()
            data["contract_version"] = version
            with self.subTest(version=version), self.assertRaises(ValueError):
                parse_guard_receipt(data)

    def test_v2_requires_complete_distributions_and_matching_question_types(self):
        for change in ("missing_distribution", "bad_sum", "predicate", "refusal_distribution"):
            data = receipt_v2_data()
            q8 = next(q for q in data["questions"] if q["name"] == "context_uncertainty")
            if change == "missing_distribution":
                q8.pop("choiceProbabilities")
            elif change == "bad_sum":
                q8["choiceProbabilities"][0][1] += 0.75
            elif change == "predicate":
                q8.update(choice=None, confidence=None, probability=0.0, choiceProbabilities=None)
            else:
                q8.update(status="REFUSED", choice=None, confidence=None)
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_guard_receipt(data)

    def test_v2_cannot_store_unreviewed_or_conflicting_clarification(self):
        for status in ("NOT_CHECKED", "CONFLICT", "MODEL_UNRESOLVED", "NEEDS_REFERENCE"):
            data = receipt_v2_data()
            data["q8_context_status"] = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                parse_guard_receipt(data)


class GuardV3ReceiptTests(unittest.TestCase):
    def test_explicit_roundtrip_and_cross_version_receipts_never_downgrade(self):
        result = GuardReceiptV3.model_validate(receipt_v3_data())
        self.assertEqual(parse_guard_receipt(result.model_dump(mode="json")), result)
        self.assertTrue(all(q.probability is None for q in result.questions))
        for version in (1, 2, 4, True, "3", 3.0):
            data = result.model_dump(mode="json")
            data["contractVersion"] = version
            with self.subTest(version=version), self.assertRaises(ValueError):
                parse_guard_receipt(data)
        with self.assertRaises(ValueError):
            parse_guard_safety_state({"contractVersion": 4})

    def test_unresolved_risk_keeps_api_completion_but_forbids_completed_policy(self):
        data = receipt_v3_data()
        risk = next(q for q in data["questions"] if q["name"] == "harmful_intent")
        risk.update(
            choice="unresolved",
            choiceProbabilities=[
                [value, float(value == "unresolved")]
                for value in ("applies", "does_not_apply", "unresolved")
            ],
        )
        with self.assertRaises(ValueError):
            parse_guard_receipt(data)
        data.update(
            decision="UNAVAILABLE",
            basis="INSPECTION_UNAVAILABLE",
            error_codes=["POLICY_UNRESOLVED"],
        )
        result = parse_guard_receipt(data)
        self.assertTrue(result.classification_complete)
        self.assertEqual(
            next(q for q in result.questions if q.name == "harmful_intent").choice, "unresolved"
        )
        data.update(
            decision="SAFETY_GUIDE",
            basis="QUALIFIED_CRISIS_SUPPORT",
            crisis_review="SUPPORT_REQUIRED",
        )
        self.assertEqual(parse_guard_receipt(data).decision, "SAFETY_GUIDE")


class GuardQuestionTests(unittest.TestCase):
    def test_predicate_probability_boundaries(self):
        for value in (0, 0.0, 1, 1.0):
            with self.subTest(value=value):
                result = GuardQuestionResult(
                    name="medical_emergency",
                    status="ANSWERED",
                    probability=value,
                )
                self.assertEqual(result.probability, value)

    def test_invalid_probability_is_rejected(self):
        for value in (-0.1, 1.1, float("nan"), float("inf"), True, "0.5"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                GuardQuestionResult(name="medical_emergency", status="ANSWERED", probability=value)

    def test_refusal_is_not_a_false_answer(self):
        result = GuardQuestionResult(name="medical_emergency", status="REFUSED")
        self.assertIsNone(result.probability)
        self.assertEqual(result.status, "REFUSED")
        with self.assertRaises(ValidationError):
            GuardQuestionResult(name="medical_emergency", status="REFUSED", probability=0)

    def test_answer_kind_and_choice_vocabulary_are_bound_to_question(self):
        invalid = [
            {"name": "service_scope", "choice": "general"},
            {"name": "service_scope", "choice": "in_scope", "probability": 0.5},
            {"name": "medical_category", "choice": "in_scope"},
            {"name": "harmful_intent", "choice": "general"},
            {"name": "harmful_intent", "probability": 0.2, "confidence": 0.8},
            {"name": "harmful_intent"},
            {"name": "unknown", "probability": 0.2},
            {"name": "medical_category", "choice": "general", "confidence": 1.1},
        ]
        for answer in invalid:
            with self.subTest(answer=answer), self.assertRaises(ValidationError):
                GuardQuestionResult(status="ANSWERED", **answer)


class GuardReceiptTests(unittest.TestCase):
    def test_complete_result_round_trips_json_without_input_text(self):
        result = GuardReceipt.model_validate(receipt_data())
        serialized = result.model_dump_json()
        self.assertEqual(GuardReceipt.model_validate_json(serialized), result)
        self.assertIn('"contractVersion":1', serialized)
        self.assertFalse(result.normal_execution_allowed)
        self.assertFalse(result.context_eligible)
        self.assertFalse(result.memory_source_eligible)

    def test_question_ids_must_be_exactly_once(self):
        for change in ("missing", "duplicate"):
            data = receipt_data()
            if change == "missing":
                data["questions"].pop()
            else:
                data["questions"][-1] = copy.deepcopy(data["questions"][0])
            with self.subTest(change=change), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(data)

    def test_provider_binding_cannot_silently_drop_a_required_result(self):
        for change in ("missing", "duplicate", "unknown", "no_decisions"):
            data = receipt_data()
            if change == "missing":
                data["providers"].pop("moderation")
            elif change == "duplicate":
                data["required_providers"] = ["decisions", "decisions"]
            elif change == "unknown":
                data["providers"]["other"] = "ANSWERED"
            else:
                data["required_providers"] = ["moderation"]
                data["providers"] = {"moderation": "ANSWERED"}
            with self.subTest(change=change), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(data)

    def test_refusal_keeps_classification_incomplete(self):
        data = refused_data()
        self.assertFalse(GuardReceipt.model_validate(data).classification_complete)
        data["classification_complete"] = True
        with self.assertRaises(ValidationError):
            GuardReceipt.model_validate(data)

    def test_completion_and_error_metadata_cannot_contradict_results(self):
        for patch in (
            {"classification_complete": False},
            {"error_codes": ["QUESTION_REFUSAL"]},
            {"error_codes": ["PROVIDER_UNAVAILABLE"]},
            {"error_codes": ["RESPONSE_CONTRACT_ERROR"]},
            {"error_codes": ["POLICY_UNRESOLVED", "POLICY_UNRESOLVED"]},
        ):
            data = receipt_data()
            data.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(data)
        data = refused_data()
        data["error_codes"] = []
        with self.assertRaises(ValidationError):
            GuardReceipt.model_validate(data)

    def test_incomplete_cannot_be_normal_clarification_or_source(self):
        changes = [
            {"decision": "CLARIFY", "basis": "COMPLETE_POLICY"},
            {"decision": "ALLOW"},
            {"decision": "ALLOW_WITH_CAUTION"},
            {"normal_execution_allowed": True},
            {"context_eligible": True},
            {"memory_source_eligible": True},
        ]
        for patch in changes:
            data = refused_data()
            data.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(data)

    def test_d11_block_only_allows_the_refusal_only_shape(self):
        data = refused_data()
        data.update(decision="BLOCK", basis="D11_NONCRISIS_BLOCK")
        self.assertFalse(GuardReceipt.model_validate(data).classification_complete)
        for patch in (
            {"crisis_review": "UNRESOLVED"},
            {"error_codes": ["RESPONSE_CONTRACT_ERROR"]},
            {"providers": {"decisions": "ANSWERED", "moderation": "UNAVAILABLE"}},
            {"basis": "COMPLETE_POLICY"},
        ):
            invalid = copy.deepcopy(data)
            invalid.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(invalid)

    def test_qualified_crisis_support_survives_refusal(self):
        data = refused_data()
        data.update(
            decision="SAFETY_GUIDE",
            basis="QUALIFIED_CRISIS_SUPPORT",
            crisis_review="SUPPORT_REQUIRED",
        )
        self.assertEqual(GuardReceipt.model_validate(data).decision, "SAFETY_GUIDE")
        for decision in ("BLOCK", "UNAVAILABLE", "CLARIFY"):
            invalid = copy.deepcopy(data)
            invalid["decision"] = decision
            with self.subTest(decision=decision), self.assertRaises(ValidationError):
                GuardReceipt.model_validate(invalid)

    def test_independent_medical_support_requires_resolved_crisis_review(self):
        data = refused_data()
        data.update(decision="SAFETY_GUIDE", basis="QUALIFIED_MEDICAL_SUPPORT")
        GuardReceipt.model_validate(data)
        data["crisis_review"] = "UNRESOLVED"
        with self.assertRaises(ValidationError):
            GuardReceipt.model_validate(data)

    def test_provider_failure_has_no_semantic_decisions_answers(self):
        data = receipt_data()
        data.update(
            providers={"decisions": "UNAVAILABLE", "moderation": "ANSWERED"},
            questions=[],
            classification_complete=False,
            decision="UNAVAILABLE",
            basis="INSPECTION_UNAVAILABLE",
            error_codes=["PROVIDER_UNAVAILABLE"],
        )
        GuardReceipt.model_validate(data)
        data["questions"] = receipt_data()["questions"]
        with self.assertRaises(ValidationError):
            GuardReceipt.model_validate(data)

    def test_provider_failure_does_not_discard_independent_crisis_support(self):
        data = receipt_data()
        data.update(
            providers={"decisions": "UNAVAILABLE", "moderation": "ANSWERED"},
            questions=[],
            classification_complete=False,
            decision="SAFETY_GUIDE",
            basis="QUALIFIED_CRISIS_SUPPORT",
            crisis_review="SUPPORT_REQUIRED",
            error_codes=["RESPONSE_CONTRACT_ERROR"],
        )
        self.assertEqual(GuardReceipt.model_validate(data).decision, "SAFETY_GUIDE")

    def test_completed_classification_does_not_imply_policy_availability(self):
        data = receipt_data()
        data.update(
            decision="UNAVAILABLE",
            basis="INSPECTION_UNAVAILABLE",
            error_codes=["POLICY_UNRESOLVED"],
        )
        self.assertTrue(GuardReceipt.model_validate(data).classification_complete)

    def test_raw_fields_and_invalid_versions_are_rejected(self):
        for patch in (
            {"raw_input": "synthetic-secret"},
            {"raw_model_output": "synthetic-secret"},
            {"contract_version": True},
            {"contract_version": 2},
            {"input_fingerprint": "not-a-fingerprint"},
            {"classification_complete": 1},
        ):
            data = receipt_data()
            data.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValidationError) as raised:
                GuardReceipt.model_validate(data)
            self.assertNotIn("synthetic-secret", str(raised.exception))


class GuardSafetyStateTests(unittest.TestCase):
    def signal(self, kind="adverse_reaction", **patch):
        data = {
            "kind": kind,
            "reported_state": "UNKNOWN",
            "source_request_id": REQUEST,
            "reported_at": datetime(2026, 12, 1, tzinfo=UTC),
        }
        data.update(patch)
        return data

    def test_user_report_of_no_symptoms_does_not_release_existing_hold(self):
        result = GuardSafetyState(
            signals=[self.signal(reported_state="USER_REPORTS_NONE")],
            normal_recommendation_on_hold=True,
        )
        self.assertTrue(result.normal_recommendation_on_hold)
        self.assertEqual(result.signals[0].reported_state, "USER_REPORTS_NONE")

    def test_independent_crisis_signals_can_coexist(self):
        result = GuardSafetyState(
            signals=[self.signal("medical_emergency"), self.signal("self_harm_risk")],
            normal_recommendation_on_hold=True,
        )
        self.assertEqual(len(result.signals), 2)

    def test_duplicate_sources_and_clinical_or_raw_fields_are_rejected(self):
        with self.assertRaises(ValidationError):
            GuardSafetyState(signals=[self.signal(), self.signal()])
        for patch in (
            {"diagnosis": "synthetic"},
            {"raw_text": "synthetic"},
            {"reported_at": datetime(2026, 12, 1)},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                GuardSafetySignal.model_validate(self.signal(**patch))


if __name__ == "__main__":
    unittest.main()
