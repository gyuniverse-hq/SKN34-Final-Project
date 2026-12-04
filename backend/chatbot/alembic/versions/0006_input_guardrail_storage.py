"""Prepare guard storage; apply only with the coordinated ORM/receipt implementation.

This draft is not applied by importing it. Version zero denotes legacy handling;
enabled writers must explicitly use the guarded contract version. This metadata
does not by itself prevent an old application from writing legacy rows.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0006_input_guardrail_storage"
down_revision = "0005_g7_memory_settings"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "chat_conversations",
        sa.Column(
            "guard_state_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "chat_turns",
        sa.Column("guard_contract_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "chat_conversations_guard_state_object",
        "chat_conversations",
        "jsonb_typeof(guard_state_json) = 'object'",
    )
    op.create_check_constraint(
        "chat_turns_guard_version_nonnegative",
        "chat_turns",
        "guard_contract_version >= 0",
    )
    op.create_check_constraint(
        "chat_turns_guard_chat_operation",
        "chat_turns",
        "guard_contract_version = 0 OR operation = 'chat'",
    )
    op.create_check_constraint(
        "chat_turns_guard_committed_receipt",
        "chat_turns",
        "guard_contract_version = 0 OR status <> 'COMMITTED' OR COALESCE("
        "jsonb_typeof(result_payload) = 'object' "
        "AND result_payload->>'kind' IN ('INPUT_GUARD_TERMINAL', 'INPUT_GUARD_EXECUTED') "
        "AND result_payload->'contractVersion' = to_jsonb(guard_contract_version), FALSE)",
    )


def downgrade():
    # Keep the emptiness check and column removal in one locked migration transaction.
    op.execute("LOCK TABLE chat_conversations, chat_turns IN ACCESS EXCLUSIVE MODE")
    populated = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM chat_conversations "
            "WHERE guard_state_json <> '{}'::jsonb) "
            "OR EXISTS (SELECT 1 FROM chat_turns WHERE guard_contract_version <> 0)"
        )
    )
    if populated:
        raise RuntimeError("Guard data must be handled explicitly before removing guard storage")
    for name in (
        "chat_turns_guard_committed_receipt",
        "chat_turns_guard_chat_operation",
        "chat_turns_guard_version_nonnegative",
    ):
        op.drop_constraint(name, "chat_turns", type_="check")
    op.drop_constraint("chat_conversations_guard_state_object", "chat_conversations", type_="check")
    op.drop_column("chat_turns", "guard_contract_version")
    op.drop_column("chat_conversations", "guard_state_json")
