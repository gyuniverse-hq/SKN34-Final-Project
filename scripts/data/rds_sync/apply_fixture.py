"""Phase 4 durable apply and independent audit, ONLY on the named test DB.

No production host, AWS write Job or generic target selector is exposed. A
fixture preview proof is consistency evidence, not an authorization signature.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from compare_manifests import load, require
from db_cutover_manifest import digest
from delta_package import (
    TARGET_DB,
    assert_state,
    capture_state,
    connect_fixture,
    execute_fixture_operations,
    reject_user_triggers,
    require_fixture,
    safe_table,
    validate_package,
    verify_target_contracts,
)
from row_plan import write_json

CONFIRM = "commit-dedicated-fixture-only"


def validate_preview_proof(package, proof, confirm):
    require(confirm == CONFIRM, "Explicit fixture-only confirmation required")
    require(isinstance(proof, dict), "Successful preview proof required")
    body = package["body"]
    expected = {
        "mode": "fixture_preview_rolled_back",
        "package_sha256": package["sha256"],
        "counts": body["counts"],
        "target_fixture": TARGET_DB,
        "rollback_verified": True,
        "expected_before_sha256": digest(body["before"]),
        "expected_after_sha256": digest(body["after"]),
        "note": "Fixture only; no permission to apply in production.",
    }
    require(
        proof == expected and proof["rollback_verified"] is True,
        "Preview proof does not match this exact package and verified rollback",
    )


async def apply_fixture(conn, package, proof, scope, policy, local_inv, aws_inv, confirm):
    body = validate_package(package, scope, policy, local_inv, aws_inv)
    validate_preview_proof(package, proof, confirm)
    require(
        await conn.fetchval("SELECT current_database()") == TARGET_DB,
        "Commit strictly requires dedicated target fixture",
    )
    require(not conn.is_in_transaction(), "Apply must own the transaction")
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    baseline_verified = False
    try:
        # Lock only the isolated fixture's tables, never project production
        # runtime tables. Lock acquisition is before the baseline read.
        tables = ", ".join(safe_table(t) for t in sorted(body["before"]["tables"]))
        await conn.execute(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        await require_fixture(conn, "aws")
        await reject_user_triggers(conn)
        assert_state(await capture_state(conn, "aws"), body["before"], "Apply target baseline")
        baseline_verified = True
        await verify_target_contracts(conn, body)
        await execute_fixture_operations(conn, body, "Apply expected state before commit")
    except BaseException:
        await tx.rollback()
        if baseline_verified:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                assert_state(
                    await capture_state(conn, "aws"), body["before"], "Failed apply rollback audit"
                )
        raise
    # A network error during commit is not an instruction to rerun an INSERT.
    try:
        await tx.commit()
    except BaseException as exc:
        raise RuntimeError(
            "FIXTURE_COMMIT_OUTCOME_UNKNOWN: inspect target; do not retry blindly"
        ) from exc
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            assert_state(
                await capture_state(conn, "aws"), body["after"], "Independent committed audit"
            )
    except BaseException as exc:
        raise RuntimeError(
            "FIXTURE_COMMITTED_AUDIT_FAILED: commit completed; inspect, do not reapply"
        ) from exc
    return {
        "mode": "fixture_applied_verified",
        "package_sha256": package["sha256"],
        "preview_proof_sha256": digest(proof),
        "target_fixture": TARGET_DB,
        "counts": body["counts"],
        "committed": True,
        "independent_audit_verified": True,
        "expected_before_sha256": digest(body["before"]),
        "expected_after_sha256": digest(body["after"]),
        "note": (
            "Committed only on the dedicated isolated fixture. "
            "Not a production apply authorization."
        ),
    }


async def cli(a):
    require(not a.output.exists(), "Use a fresh output path")
    package, proof = load(a.package), load(a.preview_proof)
    scope, policy = load(a.scope), load(a.policy)
    local, aws = load(a.local_inventory), load(a.aws_inventory)
    # Fail before requesting the DB password if package/confirmation is invalid.
    validate_package(package, scope, policy, local, aws)
    validate_preview_proof(package, proof, a.confirm)
    conn = await connect_fixture("aws")
    try:
        result = await apply_fixture(conn, package, proof, scope, policy, local, aws, a.confirm)
    finally:
        await conn.close()
    write_json(a.output, result)
    print("APPLIED AND VERIFIED IN DEDICATED FIXTURE ONLY:", a.output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for arg in (
        "package",
        "preview-proof",
        "scope",
        "policy",
        "local-inventory",
        "aws-inventory",
        "output",
    ):
        p.add_argument("--" + arg, type=Path, required=True)
    p.add_argument("--confirm", required=True, choices=[CONFIRM])
    asyncio.run(cli(p.parse_args()))
