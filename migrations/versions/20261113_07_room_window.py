# Tracks whether a physical room has a window, for the floor plan and filters. This is a historical migration; existing databases run it in revision-chain order.
"""Room window flag for the front-desk ventilation filter

Revision ID: 20261113_07
Revises: 20261113_06
Create Date: 2026-11-13 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = "20261113_07"
down_revision = "20261113_06"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade applies only the changes this revision needs; routine updates run through flask db upgrade.
    op.add_column(
        "rooms",
        sa.Column(
            "has_window",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade():
    # Restore the previous schema as defined by this revision; data fixes are not always reversible automatically.
    op.drop_column("rooms", "has_window")
