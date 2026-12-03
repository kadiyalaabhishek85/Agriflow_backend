"""Persist settlement method and payment proof object path."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e7f8a9b0c1d2"
down_revision: Union[str, None] = "d6e7f8a9b0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column("payment_method", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column("payment_proof_path", sa.String(length=500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("transactions", "payment_proof_path")
    op.drop_column("transactions", "payment_method")
