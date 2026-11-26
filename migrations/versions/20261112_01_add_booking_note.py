# Adds a customer note field of up to 100 characters to bookings. This is a historical migration; existing databases run it in revision-chain order.
"""Add booking note and created_at

Revision ID: 20261112_01
Revises: 5138518c49b2
Create Date: 2026-11-12 10:30:00
"""
from alembic import op
import sqlalchemy as sa


revision = "20261112_01"
down_revision = "5138518c49b2"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade applies only the changes this revision needs; routine updates run through flask db upgrade.
    op.add_column("bookings", sa.Column("note", sa.String(length=100), nullable=True))
    op.add_column(
        "bookings",
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )


def downgrade():
    # Restore the previous schema as defined by this revision; data fixes are not always reversible automatically.
    op.drop_column("bookings", "created_at")
    op.drop_column("bookings", "note")
