# Database schema: the models describe columns, relationships and constraints; a structure change needs a new migration, not just edits to the Python files.
from datetime import datetime, timezone

from flask_login import UserMixin
from sqlalchemy.dialects.mysql import DATETIME

from .extensions import db


GUEST = "guest"
STAFF = "staff"
MANAGER = "manager"


def utc_now():
    # The schema uses second-precision DATETIME. Avoid rounding writes into the future.
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


class User(UserMixin, db.Model):
    # Login accounts and roles; deactivated accounts keep their historical links, so action records are never deleted outright.
    __tablename__ = "users"
    __table_args__ = (
        db.CheckConstraint("role IN ('guest', 'staff', 'manager')", name="ck_users_role"),
    )

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(254), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(16), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)

    @property
    def is_active(self):
        return self.active


class Customer(db.Model):
    # Guest profiles; online customers are linked to an account, while walk-in customers may have a profile without any login.
    __tablename__ = "customers"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.ForeignKey("users.id"), unique=True)
    name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(40), index=True)
    user = db.relationship(User)


class CustomerPhoneLock(db.Model):
    # Mutual-exclusion record for creating profiles with the same phone number; the digest is only a concurrency key, not proof of identity.
    """Coordinate walk-in registration without making a phone a unique identity."""
    __tablename__ = "customer_phone_locks"

    lock_key = db.Column(db.String(64), primary_key=True)


class RoomType(db.Model):
    # Publicly sold room types with capacity, bed type and base price; one room type may map to many physical rooms.
    __tablename__ = "room_types"
    __table_args__ = (
        db.CheckConstraint("capacity > 0", name="ck_room_types_capacity"),
        db.CheckConstraint("base_price >= 0", name="ck_room_types_price"),
        db.CheckConstraint(
            "bed_type IN ('single', 'double', 'twin', 'king', 'studio', 'suite')",
            name="ck_room_types_bed_type",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=False)
    capacity = db.Column(db.Integer, nullable=False)
    base_price = db.Column(db.Numeric(10, 2), nullable=False)
    listed = db.Column(db.Boolean, nullable=False, default=True)
    bed_type = db.Column(db.String(20), nullable=False, default="double", index=True)


class Room(db.Model):
    # Physical rooms with operating and housekeeping state; last_allocated_at drives rotation during automatic allocation.
    __tablename__ = "rooms"
    __table_args__ = (
        db.CheckConstraint(
            "operational_until IS NULL OR operational_until > operational_from",
            name="ck_rooms_operational_range",
        ),
        db.CheckConstraint("housekeeping IN ('clean', 'dirty')", name="ck_rooms_housekeeping"),
    )

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(20), unique=True, nullable=False)
    room_type_id = db.Column(db.ForeignKey("room_types.id"), index=True, nullable=False)
    operational_from = db.Column(db.Date, nullable=False)
    operational_until = db.Column(db.Date)
    housekeeping = db.Column(
        db.String(16), nullable=False, default="clean", server_default="clean"
    )
    has_window = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.true()
    )
    last_allocated_at = db.Column(db.DateTime().with_variant(DATETIME(fsp=6), "mysql"))


class PriceRule(db.Model):
    # Price rules effective over a date range; edits only affect future quotes and never existing booking snapshots.
    __tablename__ = "price_rules"
    __table_args__ = (
        db.CheckConstraint("end_date > start_date", name="ck_price_rules_range"),
        db.CheckConstraint("kind IN ('season', 'date')", name="ck_price_rules_kind"),
        db.CheckConstraint("amount >= 0", name="ck_price_rules_amount"),
        db.Index("ix_price_rules_scope", "room_type_id", "kind", "active", "start_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    room_type_id = db.Column(db.ForeignKey("room_types.id"), nullable=False)
    kind = db.Column(db.String(12), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())


class RoomBlock(db.Model):
    # Maintenance block periods; records are kept when deactivated, and any conflict with an existing booking must be handled separately.
    __tablename__ = "room_blocks"
    __table_args__ = (db.CheckConstraint("end_date > start_date", name="ck_room_blocks_range"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.ForeignKey("rooms.id"), index=True, nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    reason = db.Column(db.String(240), nullable=False)
    created_by_id = db.Column(db.ForeignKey("users.id"))
    effective = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())

    room = db.relationship("Room")
    creator = db.relationship("User", foreign_keys=[created_by_id])


class Booking(db.Model):
    # Booking header; the actor plus idempotency key prevents duplicate creation, and the cancellation deadline and confirmed price form the booking agreement.
    __tablename__ = "bookings"
    __table_args__ = (
        db.UniqueConstraint("actor_user_id", "idempotency_key", name="uq_booking_actor_key"),
        db.CheckConstraint("check_out > check_in", name="ck_bookings_stay_range"),
    )

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.ForeignKey("customers.id"), nullable=False)
    room_id = db.Column(db.ForeignKey("rooms.id"), nullable=False)
    room_type_id = db.Column(db.ForeignKey("room_types.id"), nullable=False)
    actor_user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    idempotency_key = db.Column(db.String(64), nullable=False)
    request_digest = db.Column(db.String(64), nullable=False)
    check_in = db.Column(db.Date, nullable=False)
    check_out = db.Column(db.Date, nullable=False)
    # Snapshot of the free-cancellation deadline agreed when the booking was made.
    # A later date change may only bring it forward, never extend it.
    cancel_by = db.Column(db.DateTime)
    guests = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="confirmed")
    total = db.Column(db.Numeric(12, 2), nullable=False)
    note = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    expected_arrival = db.Column(db.Time)
    checked_in_at = db.Column(db.DateTime)
    checked_out_at = db.Column(db.DateTime)
    no_show_at = db.Column(db.DateTime)
    no_show_reason = db.Column(db.String(240))
    last_contact_at = db.Column(db.DateTime)
    last_contact_result = db.Column(db.String(40))

    customer = db.relationship(Customer, lazy="joined")
    room = db.relationship(Room, lazy="joined")
    room_type = db.relationship(RoomType, lazy="joined")
    price_lines = db.relationship(
        "BookingPriceLine", order_by="BookingPriceLine.stay_date", lazy="selectin"
    )

    @property
    def reference(self):
        return f"BK-{self.id:06d}"

    @property
    def nights(self):
        return (self.check_out - self.check_in).days


class RoomNight(db.Model):
    # Occupancy of one room for one night; the unique (room_id, stay_date) constraint is the last safeguard against double booking.
    __tablename__ = "room_nights"
    __table_args__ = (db.UniqueConstraint("room_id", "stay_date", name="uq_room_night"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.ForeignKey("rooms.id"), nullable=False)
    stay_date = db.Column(db.Date, nullable=False)
    booking_id = db.Column(db.ForeignKey("bookings.id"), index=True, nullable=False)


class BookingPriceLine(db.Model):
    # Per-night price snapshot for a booking; current rates must never overwrite amounts that were already confirmed.
    __tablename__ = "booking_price_lines"
    __table_args__ = (
        db.UniqueConstraint("booking_id", "stay_date", name="uq_booking_price_night"),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.ForeignKey("bookings.id"), nullable=False)
    stay_date = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    price_rule_id = db.Column(db.ForeignKey("price_rules.id"))


class AuditLog(db.Model):
    # Read-only action history: records the actor, action, object, time and reason.
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    actor_user_id = db.Column(db.ForeignKey("users.id"), index=True, nullable=False)
    action = db.Column(db.String(48), nullable=False)
    object_type = db.Column(db.String(32), nullable=False)
    object_id = db.Column(db.Integer, nullable=False)
    result = db.Column(db.String(20), nullable=False, default="success")
    occurred_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    reason = db.Column(db.String(240))
    details = db.Column(db.JSON)
    actor = db.relationship(User)


class BlacklistEntry(db.Model):
    # History of blacklist activation and removal; new business is restricted but the customer's existing bookings are never deleted.
    __tablename__ = "blacklist_entries"

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.ForeignKey("customers.id"), index=True, nullable=False)
    actor_user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    reason = db.Column(db.String(240), nullable=False)
    effective_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    removed_at = db.Column(db.DateTime)
    customer = db.relationship(Customer)


class BookingRequest(db.Model):
    # Customer request queue; target stores the requested values, and no order is changed while the request is pending.
    __tablename__ = "booking_requests"

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.ForeignKey("bookings.id"), nullable=False, index=True)
    kind = db.Column(db.String(24), nullable=False)
    target = db.Column(db.JSON)
    reason = db.Column(db.String(240))
    submitted_by = db.Column(db.ForeignKey("users.id"), nullable=False)
    submitted_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    handled_by = db.Column(db.ForeignKey("users.id"))
    handled_at = db.Column(db.DateTime)
    comment = db.Column(db.String(240))

    booking = db.relationship("Booking")
    submitter = db.relationship("User", foreign_keys=[submitted_by])


class PaymentRecord(db.Model):
    # Simulated payment and refund ledger; the refundable amount is successful payments minus successful refunds.
    __tablename__ = "payment_records"
    __table_args__ = (
        db.CheckConstraint("kind IN ('payment', 'refund')", name="ck_payment_records_kind"),
        db.CheckConstraint("amount > 0", name="ck_payment_records_amount"),
        db.CheckConstraint("result IN ('success', 'failed')", name="ck_payment_records_result"),
        db.UniqueConstraint("actor_user_id", "idempotency_key", name="uq_payment_actor_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.ForeignKey("bookings.id"), nullable=False, index=True)
    request_id = db.Column(db.ForeignKey("booking_requests.id"))
    kind = db.Column(db.String(12), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    actor_user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    result = db.Column(db.String(12), nullable=False, default="success")
    occurred_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    reference = db.Column(db.String(64), nullable=False, unique=True)
    idempotency_key = db.Column(db.String(64))
