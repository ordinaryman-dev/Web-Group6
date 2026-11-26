# Extends the bed type options to support Studio rooms. This is a historical migration; existing databases run it in revision-chain order.
"""Add the studio bed type for the sixth room type

Revision ID: 20261114_08
Revises: 20261113_07
Create Date: 2026-11-14 21:40:00
"""
from alembic import op


revision = "20261114_08"
down_revision = "20261113_07"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade applies only the changes this revision needs; routine updates run through flask db upgrade.
    op.drop_constraint("ck_room_types_bed_type", "room_types", type_="check")
    op.create_check_constraint(
        "ck_room_types_bed_type",
        "room_types",
        "bed_type IN ('single', 'double', 'twin', 'king', 'studio', 'suite')",
    )


def downgrade():
    # Keep the rows: a studio type becomes a double type instead of being
    # deleted, so rooms, price rules and bookings keep their links.
    # Restore the previous schema as defined by this revision; data fixes are not always reversible automatically.
    op.execute("UPDATE room_types SET bed_type = 'double' WHERE bed_type = 'studio'")
    op.drop_constraint("ck_room_types_bed_type", "room_types", type_="check")
    op.create_check_constraint(
        "ck_room_types_bed_type",
        "room_types",
        "bed_type IN ('single', 'double', 'twin', 'king', 'suite')",
    )
