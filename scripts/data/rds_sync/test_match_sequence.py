"""Offline regression checks for the narrowly scoped synthetic match sequence."""

import copy
import unittest

from delta_package import MATCH_PK, MATCH_SEQ, MATCH_TABLE, sequence_plan


def scenario(source=1336, target=1325, called=True):
    scope = {
        "local_manifest": {"sequences": {MATCH_SEQ: {"last_value": source, "is_called": True}}},
        "aws_manifest": {"sequences": {MATCH_SEQ: {"last_value": target, "is_called": called}}},
    }
    contract = {"identity_sequence": {"maximum": 9223372036854775807}}
    ops = [{"operation": "insert", "pk": {MATCH_PK: str(i)}} for i in range(1326, 1337)]
    return scope, {MATCH_TABLE: contract}, {MATCH_TABLE: ops}


class MatchSequenceTests(unittest.TestCase):
    def test_historical_shape_requests_transactional_restart(self):
        plan = sequence_plan(*scenario())
        self.assertEqual(plan["next_value"], 1337)
        self.assertTrue(plan["restart_needed"])
        self.assertEqual(plan["target_after"], {"last_value": 1337, "is_called": False})

    def test_preserves_advanced_target(self):
        plan = sequence_plan(*scenario(target=1400))
        self.assertEqual(plan["next_value"], 1401)
        self.assertFalse(plan["restart_needed"])
        self.assertEqual(plan["target_after"], {"last_value": 1400, "is_called": True})

    def test_uncalled_target_equal_to_desired_preserves_state(self):
        plan = sequence_plan(*scenario(target=1337, called=False))
        self.assertEqual(plan["next_value"], 1337)
        self.assertFalse(plan["restart_needed"])

    def test_never_corrects_an_unmodified_identity_table(self):
        scope, contracts, operations = scenario()
        operations[MATCH_TABLE] = [{"operation": "update"}]
        self.assertIsNone(sequence_plan(scope, contracts, operations))

    def test_invalid_id_and_exhausted_sequence_blocked(self):
        for invalid in ("0", "01326", "9223372036854775807", "1326.0", "-1"):
            args = copy.deepcopy(scenario())
            args[2][MATCH_TABLE][0]["pk"][MATCH_PK] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sequence_plan(*args)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            sequence_plan(*scenario(source=9223372036854775807))


if __name__ == "__main__":
    unittest.main()
