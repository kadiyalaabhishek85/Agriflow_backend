"""Add push_deliveries table for event+device deduplication and retries."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f8a9b0c1d2e3"
down_revision: Union[str, None] = "e7f8a9b0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "push_deliveries",
        sa.Column("event_key", sa.String(length=180), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("fcm_token", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_key", "fcm_token", name="uq_push_deliveries_event_token"),
    )
    op.create_index(op.f("ix_push_deliveries_event_key"), "push_deliveries", ["event_key"], unique=False)
    op.create_index(op.f("ix_push_deliveries_user_id"), "push_deliveries", ["user_id"], unique=False)
    op.create_index("ix_push_deliveries_status_updated", "push_deliveries", ["status", "updated_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_push_deliveries_status_updated", table_name="push_deliveries")
    op.drop_index(op.f("ix_push_deliveries_user_id"), table_name="push_deliveries")
    op.drop_index(op.f("ix_push_deliveries_event_key"), table_name="push_deliveries")
    op.drop_table("push_deliveries")
