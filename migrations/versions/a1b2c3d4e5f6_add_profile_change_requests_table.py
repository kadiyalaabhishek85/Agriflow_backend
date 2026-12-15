"""Add profile_change_requests table for farmer profile change approval."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "f8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "profile_change_requests",
        sa.Column("farmer_id", sa.UUID(), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("admin_notes", sa.Text(), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(["farmer_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_profile_change_requests_farmer_id"), "profile_change_requests", ["farmer_id"], unique=False)
    op.create_index("ix_profile_change_requests_status_requested", "profile_change_requests", ["status", "requested_at"], unique=False)
    op.create_index("ix_profile_change_requests_farmer_status", "profile_change_requests", ["farmer_id", "status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_profile_change_requests_farmer_status", table_name="profile_change_requests")
    op.drop_index("ix_profile_change_requests_status_requested", table_name="profile_change_requests")
    op.drop_index(op.f("ix_profile_change_requests_farmer_id"), table_name="profile_change_requests")
    op.drop_table("profile_change_requests")
