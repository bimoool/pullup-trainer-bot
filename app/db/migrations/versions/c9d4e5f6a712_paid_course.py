"""Paid course activation, opt-in reminders and grant decisions."""

import sqlalchemy as sa
from alembic import op

revision = "c9d4e5f6a712"
down_revision = "b5d8e1f3a6c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pending_payments", sa.Column("amount_rub", sa.Integer()))
    op.add_column("users", sa.Column("paid_course", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("activation_deadline_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("pending_days", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("users", sa.Column("sales_consent_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("sales_stage", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("users", sa.Column("sales_last_sent_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("sales_last_key", sa.String(100)))
    op.create_table(
        "course_grants",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False, unique=True),
        sa.Column("reason", sa.String(500)),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("pending_payments", "amount_rub")
    op.drop_table("course_grants")
    for column in (
        "sales_last_key", "sales_last_sent_at", "sales_stage", "sales_consent_at",
        "pending_days", "activation_deadline_at", "paid_course",
    ):
        op.drop_column("users", column)
