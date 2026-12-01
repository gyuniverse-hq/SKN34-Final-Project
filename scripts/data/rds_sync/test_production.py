"""Offline tests for the production apply path (no database or AWS access)."""

from __future__ import annotations

import asyncio
import copy
import json
import unittest
from pathlib import Path

from compare_manifests import load
from db_cutover_manifest import digest
from production import (
    BEGIN,
    CACHE_PREFIXES,
    CONFIRM_APPLY,
    END,
    assert_checked,
    assert_partial,
    build_target_job,
    clear_caches,
    extract_proof,
    package_admin_conflicts,
    plan_admin_conflicts,
    preview_proof,
    proof_log,
    split_state,
    validate_preview_proof,
)

ROOT = Path(__file__).resolve().parent
POLICY = load(ROOT / "table_policy.json")
IMAGE = "027099020675.dkr.ecr.ap-northeast-2.amazonaws.com/vishue-api@sha256:" + "a" * 64
CA = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
TINY_POLICY_MAP = {
    "public.products": {"kind": "data", "treatment": "candidate"},
    "public.members": {"kind": "runtime", "treatment": "preserve"},
    "public.alembic_version": {"kind": "system", "treatment": "check_only"},
}
OWNERS = {
    "public.members_id_seq": "public.members",
    "public.products_id_seq": "public.products",
}


def state(products="p0", members="m0", member_seq=1, product_seq=1):
    return {
        "database": "vishue",
        "schemas": ["public"],
        "application_schema_candidates": ["public"],
        "alembic_versions": ["0045"],
        "extensions": {"plpgsql": "1.0"},
        "schema_fingerprints": {"public": "s0"},
        "tables": {
            "public.products": {"rows": 1, "sha256": products},
            "public.members": {"rows": 1, "sha256": members},
            "public.alembic_version": {"rows": 1, "sha256": "v"},
        },
        "sequences": {
            "public.members_id_seq": {"last_value": member_seq, "is_called": True},
            "public.products_id_seq": {"last_value": product_seq, "is_called": True},
        },
    }


def package():
    body = {
        "counts": {"insert": 1, "update": 0, "target_only": 0},
        "before": {"tables": {"public.products": "x"}},
        "after": {"tables": {"public.products": "y"}},
    }
    return {"body": body, "sha256": digest(body)}


class ScopedStateTests(unittest.TestCase):
    def test_runtime_drift_is_ignored(self):
        before = state()
        live = state(members="m1", member_seq=9)
        assert_checked(live, before, TINY_POLICY_MAP, OWNERS, "baseline")
        _, runtime_before = split_state(before, TINY_POLICY_MAP, OWNERS)
        _, runtime_live = split_state(live, TINY_POLICY_MAP, OWNERS)
        self.assertNotEqual(runtime_before, runtime_live)

    def test_common_data_and_its_sequence_are_checked(self):
        with self.assertRaisesRegex(ValueError, "tables differ: public.products"):
            assert_checked(state(products="p1"), state(), TINY_POLICY_MAP, OWNERS, "baseline")
        with self.assertRaisesRegex(ValueError, "sequences differ: public.products_id_seq"):
            assert_checked(state(product_seq=5), state(), TINY_POLICY_MAP, OWNERS, "baseline")

    def test_schema_revision_extension_are_checked(self):
        for field, value in (
            ("alembic_versions", ["0046"]),
            ("schema_fingerprints", {"public": "s1"}),
            ("extensions", {"plpgsql": "2.0"}),
        ):
            live = state()
            live[field] = value
            with self.assertRaisesRegex(ValueError, field):
                assert_checked(live, state(), TINY_POLICY_MAP, OWNERS, "baseline")

    def test_unclassified_table_blocks(self):
        live = state()
        live["tables"]["public.new_table"] = {"rows": 0, "sha256": "e"}
        with self.assertRaisesRegex(ValueError, "reviewed policy"):
            split_state(live, TINY_POLICY_MAP, OWNERS)

    def test_unowned_sequence_is_checked(self):
        live, before = state(), state()
        live["sequences"]["public.orphan_seq"] = {"last_value": 2, "is_called": True}
        before["sequences"]["public.orphan_seq"] = {"last_value": 1, "is_called": True}
        with self.assertRaisesRegex(ValueError, "orphan_seq"):
            assert_checked(live, before, TINY_POLICY_MAP, OWNERS, "baseline")


class PartialStateTests(unittest.TestCase):
    def test_only_named_tables_and_global_state_are_compared(self):
        expected = state()
        live = state(members="m9", member_seq=7)
        live["tables"].pop("public.alembic_version")  # not captured in a partial state
        assert_partial(live, expected, ["public.products"], TINY_POLICY_MAP, OWNERS, "after")
        with self.assertRaisesRegex(ValueError, "tables differ: public.products"):
            assert_partial(
                state(products="p1"),
                expected,
                ["public.products"],
                TINY_POLICY_MAP,
                OWNERS,
                "after",
            )

    def test_schema_revision_and_data_sequences_still_checked(self):
        for change in ("schema_fingerprints", "alembic_versions", "product_seq"):
            live = state(product_seq=5) if change == "product_seq" else state()
            if change == "schema_fingerprints":
                live[change] = {"public": "s1"}
            elif change == "alembic_versions":
                live[change] = ["0047"]
            with self.assertRaises(ValueError):
                assert_partial(live, state(), ["public.products"], TINY_POLICY_MAP, OWNERS, "after")


class AdminManagedColumnTests(unittest.TestCase):
    def test_plan_with_admin_column_change_is_flagged(self):
        plan = {
            "tables": {
                "public.makeup_looks": {
                    "update_candidates": [
                        {"changed_columns": ["catalog_title"]},
                        {"changed_columns": ["is_catalog_published", "catalog_title"]},
                    ]
                },
                "public.products": {
                    "update_candidates": [{"changed_columns": ["catalog_position"]}]
                },
            }
        }
        self.assertEqual(plan_admin_conflicts(plan), ["public.makeup_looks.is_catalog_published"])

    def test_inserts_and_other_columns_are_allowed(self):
        body = {
            "operations": {
                "public.makeup_looks": [
                    {"operation": "insert", "values": {"id": "x", "is_catalog_published": "false"}},
                    {"operation": "update", "values": {"catalog_title": "new"}},
                ]
            }
        }
        self.assertEqual(package_admin_conflicts(body), [])
        body["operations"]["public.makeup_looks"].append(
            {"operation": "update", "values": {"catalog_position": "3"}}
        )
        self.assertEqual(package_admin_conflicts(body), ["public.makeup_looks.catalog_position"])


class ProofTests(unittest.TestCase):
    def test_preview_proof_must_match_package(self):
        pkg = package()
        proof = {**preview_proof(pkg, "production"), "captured_at": "2026-12-01T00:00:00+00:00"}
        validate_preview_proof(pkg, proof, "production")
        other = copy.deepcopy(pkg)
        other["body"]["counts"]["insert"] = 2
        other["sha256"] = digest(other["body"])
        with self.assertRaisesRegex(ValueError, "Preview proof"):
            validate_preview_proof(other, proof, "production")
        with self.assertRaisesRegex(ValueError, "Preview proof"):
            validate_preview_proof(pkg, {**proof, "rollback_verified": False}, "production")
        with self.assertRaisesRegex(ValueError, "Preview proof"):
            validate_preview_proof(pkg, proof, "fixture")

    def test_log_round_trip_and_partial_log(self):
        result = {"mode": "production_preview_rolled_back", "counts": {"insert": 1}}
        log = "noise\n" + proof_log(result) + "\nmore"
        self.assertEqual(extract_proof(log), result)
        with self.assertRaisesRegex(ValueError, "partial"):
            extract_proof(f"{BEGIN}\n{{}}\n")
        with self.assertRaisesRegex(ValueError, "partial"):
            extract_proof(proof_log(result) + "\n" + proof_log(result))
        self.assertNotIn(END, json.dumps(result))


class JobTests(unittest.TestCase):
    def scope(self):
        return {"selected_tables": ["public.products"], "note": "test"}

    def test_preview_job_shape(self):
        pkg = package()
        job = build_target_job(
            "preview", "vishue-sync-preview-1", IMAGE, CA, pkg, self.scope(), POLICY
        )
        cm, j = job["items"]
        self.assertEqual(cm["metadata"]["name"], "vishue-sync-preview-1-files")
        self.assertTrue(cm["immutable"])
        self.assertEqual(json.loads(cm["data"]["package.json"])["sha256"], pkg["sha256"])
        self.assertNotIn("preview-proof.json", cm["data"])
        spec = j["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        env = {e["name"]: e for e in spec["containers"][0]["env"]}
        self.assertEqual(env["SYNC_MODE"]["value"], "preview")
        self.assertEqual(env["PACKAGE_SHA256"]["value"], pkg["sha256"])
        self.assertNotIn("REDIS_URL", env)
        self.assertIn("secretKeyRef", env["DATABASE_URL"]["valueFrom"])
        self.assertEqual(j["spec"]["backoffLimit"], 0)

    def test_apply_job_requires_proof_and_snapshot(self):
        pkg = package()
        proof = preview_proof(pkg, "production")
        with self.assertRaisesRegex(ValueError, "Preview proof"):
            build_target_job(
                "apply",
                "vishue-sync-apply-1",
                IMAGE,
                CA,
                pkg,
                self.scope(),
                POLICY,
                None,
                "vishue-before-sync",
            )
        with self.assertRaisesRegex(ValueError, "snapshot"):
            build_target_job(
                "apply",
                "vishue-sync-apply-1",
                IMAGE,
                CA,
                pkg,
                self.scope(),
                POLICY,
                proof,
                "Bad_Snapshot",
            )
        job = build_target_job(
            "apply",
            "vishue-sync-apply-1",
            IMAGE,
            CA,
            pkg,
            self.scope(),
            POLICY,
            proof,
            "vishue-before-sync",
        )
        env = {
            e["name"]: e
            for e in job["items"][1]["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["SYNC_CONFIRM"]["value"], CONFIRM_APPLY)
        self.assertEqual(env["RDS_SNAPSHOT_ID"]["value"], "vishue-before-sync")
        self.assertIn("secretKeyRef", env["REDIS_URL"]["valueFrom"])

    def test_rejects_tag_image_bad_name_and_private_key(self):
        pkg = package()
        tag = "027099020675.dkr.ecr.ap-northeast-2.amazonaws.com/vishue-api:sha-d6d6b37"
        with self.assertRaises(ValueError):
            build_target_job("preview", "vishue-sync-1", tag, CA, pkg, self.scope(), POLICY)
        with self.assertRaises(ValueError):
            build_target_job("preview", "Bad_Name", IMAGE, CA, pkg, self.scope(), POLICY)
        with self.assertRaises(ValueError):
            build_target_job(
                "preview", "vishue-sync-1", IMAGE, CA + "PRIVATE KEY", pkg, self.scope(), POLICY
            )


class CacheTests(unittest.TestCase):
    def test_clears_api_catalog_prefixes(self):
        class Fake:
            def __init__(self):
                self.calls = []

            async def delete_prefix(self, prefix):
                self.calls.append(prefix)
                return 2

        fake = Fake()
        result = asyncio.run(clear_caches(fake))
        self.assertEqual(fake.calls, list(CACHE_PREFIXES))
        self.assertTrue(result["cleared"])

    def test_cache_failure_is_reported_not_raised(self):
        class Broken:
            async def delete_prefix(self, prefix):
                raise ConnectionError("redis down")

        result = asyncio.run(clear_caches(Broken()))
        self.assertFalse(result["cleared"])
        self.assertEqual(result["error"], "ConnectionError")
        self.assertFalse(asyncio.run(clear_caches(None))["cleared"])


if __name__ == "__main__":
    unittest.main()
