"""Admin runtime overrides for experiment flags (ops console).

Revision ID: 0046
Revises: 0045
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_runtime_settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value_json", pg.JSONB(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("updated_by", sa.String(64)),
        sa.CheckConstraint("jsonb_typeof(value_json) = 'object'", name="ck_admin_runtime_json"),
    )


def downgrade() -> None:
    op.drop_table("admin_runtime_settings")
