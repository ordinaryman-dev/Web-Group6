# Adds the expected arrival time to bookings so staff can decide when to contact the guest and handle a no-show. This is a historical migration; existing databases run it in revision-chain order.
"""Front desk: expected arrival time on a booking

Revision ID: 20261112_03
Revises: 20261112_02
Create Date: 2026-11-12 18:20:00
"""
from alembic import op
import sqlalchemy as sa


revision = "20261112_03"
down_revision = "20261112_02"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade applies only the changes this revision needs; routine updates run through flask db upgrade.
    op.add_column("bookings", sa.Column("expected_arrival", sa.Time(), nullable=True))


def downgrade():
    # Restore the previous schema as defined by this revision; data fixes are not always reversible automatically.
    op.drop_column("bookings", "expected_arrival")
