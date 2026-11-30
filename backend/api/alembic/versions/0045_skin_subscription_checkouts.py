"""Store membership test checkout attempts and completed grants."""

import sqlalchemy as sa

from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "skin_subscription_checkouts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "member_id",
            sa.String(64),
            sa.ForeignKey("members.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("amount_krw", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payment_key", sa.String(200), unique=True),
        sa.Column("activated_until", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_skin_subscription_checkouts_member_id", "skin_subscription_checkouts", ["member_id"]
    )


def downgrade() -> None:
    op.drop_table("skin_subscription_checkouts")
