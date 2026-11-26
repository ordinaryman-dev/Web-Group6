# Adds a mutual-exclusion table for registrations sharing a phone number and closes pending requests left over from ended bookings. This is a historical migration; existing databases run it in revision-chain order.
"""Coordinate new walk-in registrations for the same contact number."""
from alembic import op
import sqlalchemy as sa


revision = "20261121_11"
down_revision = "20261121_10"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade applies only the changes this revision needs; routine updates run through flask db upgrade.
    op.create_table(
        "customer_phone_locks",
        sa.Column("lock_key", sa.String(64), primary_key=True, nullable=False),
    )
    # Reconcile old terminal orders as well as protecting future transitions.
    # No human decision is invented: the comment identifies this as upgrade work.
    op.execute("""
        UPDATE booking_requests AS request
        JOIN bookings AS booking ON booking.id = request.booking_id
        SET request.status = 'closed',
            request.handled_at = COALESCE(request.handled_at, UTC_TIMESTAMP()),
            request.comment = 'Closed during upgrade because the booking had already ended.'
        WHERE request.status = 'pending'
          AND booking.status IN ('cancelled', 'checked_out', 'no_show')
    """)


def downgrade():
    # Restore the previous schema as defined by this revision; data fixes are not always reversible automatically.
    op.drop_table("customer_phone_locks")
