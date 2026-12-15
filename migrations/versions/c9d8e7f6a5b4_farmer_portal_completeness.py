"""farmer_portal_completeness

Revision ID: c9d8e7f6a5b4
Revises: b2c3d4e5f6a7
Create Date: 2026-12-02 11:25:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9d8e7f6a5b4"
down_revision: Union[str, None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(sa.text("CREATE SEQUENCE IF NOT EXISTS farmer_code_seq START WITH 1 INCREMENT BY 1"))

    op.add_column("farmer_profiles", sa.Column("farmer_code", sa.String(length=24), nullable=True))
    op.add_column("farmer_profiles", sa.Column("alternate_phone", sa.String(length=20), nullable=True))
    op.add_column("farmer_profiles", sa.Column("gender", sa.String(length=20), nullable=True))
    op.add_column("farmer_profiles", sa.Column("date_of_birth", sa.Date(), nullable=True))
    op.add_column("farmer_profiles", sa.Column("aadhaar_number", sa.Text(), nullable=True))
    op.add_column("farmer_profiles", sa.Column("mandal", sa.String(length=100), nullable=True))
    op.add_column("farmer_profiles", sa.Column("pincode", sa.String(length=10), nullable=True))
    op.add_column("farmer_profiles", sa.Column("account_holder_name", sa.String(length=150), nullable=True))
    op.add_column("farmer_profiles", sa.Column("branch_name", sa.String(length=100), nullable=True))
    op.create_index("ix_farmer_profiles_farmer_code", "farmer_profiles", ["farmer_code"], unique=True)

    # Deterministically backfill existing farmer_profiles without farmer_code
    op.execute(
        sa.text(
            """
            UPDATE farmer_profiles
            SET farmer_code = 'FARM-' || EXTRACT(YEAR FROM COALESCE(created_at, NOW()))::int::text
                || '-' || LPAD(nextval('farmer_code_seq')::text, 5, '0')
            WHERE farmer_code IS NULL
            """
        )
    )

    op.add_column("bank_change_requests", sa.Column("account_holder_name", sa.String(length=150), nullable=True))
    op.add_column("bank_change_requests", sa.Column("branch_name", sa.String(length=100), nullable=True))

    op.add_column("booking_slots", sa.Column("vehicle_number", sa.String(length=30), nullable=True))


def downgrade() -> None:
    op.drop_column("booking_slots", "vehicle_number")

    op.drop_column("bank_change_requests", "branch_name")
    op.drop_column("bank_change_requests", "account_holder_name")

    op.drop_index("ix_farmer_profiles_farmer_code", table_name="farmer_profiles")
    op.drop_column("farmer_profiles", "branch_name")
    op.drop_column("farmer_profiles", "account_holder_name")
    op.drop_column("farmer_profiles", "pincode")
    op.drop_column("farmer_profiles", "mandal")
    op.drop_column("farmer_profiles", "aadhaar_number")
    op.drop_column("farmer_profiles", "date_of_birth")
    op.drop_column("farmer_profiles", "gender")
    op.drop_column("farmer_profiles", "alternate_phone")
    op.drop_column("farmer_profiles", "farmer_code")

    op.execute(sa.text("DROP SEQUENCE IF EXISTS farmer_code_seq"))
