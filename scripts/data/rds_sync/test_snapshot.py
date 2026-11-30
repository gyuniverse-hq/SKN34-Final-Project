"""Offline safety-contract tests for the read-only Job generator."""

import unittest

from snapshot import COLLECTOR, RUNNER, build_job

IMAGE = "027099020675.dkr.ecr.ap-northeast-2.amazonaws.com/vishue-api@sha256:" + "a" * 64
CA = "-----BEGIN CERTIFICATE-----\nTEST ONLY\n-----END CERTIFICATE-----\n"


class JobTests(unittest.TestCase):
    def test_target_and_read_only_job_contract(self):
        source = COLLECTOR.read_text(encoding="utf-8")
        result = build_job("vishue-sync-audit-example", IMAGE, CA, source)
        cm, job = result["items"]
        self.assertTrue(cm["immutable"])
        self.assertEqual(cm["data"]["db_cutover_manifest.py"], source)
        self.assertEqual(cm["data"]["run.py"], RUNNER)
        self.assertIn('"capture"', RUNNER)
        self.assertIn('"verify-full"', RUNNER)
        self.assertIn('"vishue"', RUNNER)
        self.assertEqual(job["metadata"]["namespace"], "vishue")
        spec = job["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertNotIn("initContainers", spec)
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(spec["containers"][0]["image"], IMAGE)
        self.assertIn(
            {
                "name": "DATABASE_URL",
                "valueFrom": {"secretKeyRef": {"name": "vishue-api", "key": "DATABASE_URL"}},
            },
            spec["containers"][0]["env"],
        )
        self.assertTrue(spec["containers"][0]["volumeMounts"][0]["readOnly"])

    def test_mutable_tag_rejected(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            build_job(
                "test",
                IMAGE.split("@")[0] + ":latest",
                CA,
                COLLECTOR.read_text(encoding="utf-8"),
            )

    def test_unexpected_registry_rejected(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            build_job(
                "test",
                "another.example/api@sha256:" + "a" * 64,
                CA,
                COLLECTOR.read_text(encoding="utf-8"),
            )

    def test_private_key_rejected(self):
        with self.assertRaisesRegex(ValueError, "certificate"):
            build_job("test", IMAGE, CA + "PRIVATE KEY", COLLECTOR.read_text(encoding="utf-8"))

    def test_non_readonly_collector_rejected(self):
        with self.assertRaisesRegex(ValueError, "read-only"):
            build_job("test", IMAGE, CA, "print('not the reviewed collector')")


if __name__ == "__main__":
    unittest.main()
