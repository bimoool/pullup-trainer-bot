"""Keep a one-time decision about access for existing accounts. No user reclassification here."""

import sqlalchemy as sa
from alembic import op

revision = "df7a9c5b3201"
down_revision = "c9d4e5f6a712"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("course_cohort", sa.String(16)))
    op.add_column("users", sa.Column("return_offer_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("users", "return_offer_at")
    op.drop_column("users", "course_cohort")
