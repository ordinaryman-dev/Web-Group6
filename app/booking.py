# Guest booking service: validate dates and quotes, then atomically save the booking, room nights, price snapshot and audit trail; requests only modify the booking after approval.
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from time import sleep
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context
from itsdangerous import BadData, URLSafeSerializer
from sqlalchemy import case, delete, exists, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, lazyload

from . import allocation
from .audit import record_audit
from .extensions import db
from .models import (
    BlacklistEntry,
    Booking,
    BookingPriceLine,
    BookingRequest,
    Customer,
    GUEST,
    PaymentRecord,
    Room,
    RoomBlock,
    RoomNight,
    RoomType,
    User,
    utc_now,
)
from .pricing import Rate, group_rates, quote


HOTEL_ZONE = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class Stay:
    check_in: date
    check_out: date
    guests: int


@dataclass(frozen=True)
class Quote:
    room_type: RoomType
    total: Decimal
    rates: list[Rate]


class BookingRejected(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class BookingResult:
    id: int
    total: str
    status: str


def hotel_now():
    # Business dates are always computed in Beijing time; tests can inject a fixed clock so they do not depend on the day they run.
    """Hotel wall clock.

    Worker threads that open their own Session may run without an application
    context (the concurrency tests do), so fall back to the hotel timezone instead
    of raising. Inside a request the configured clock is always used.
    """

    clock = current_app.config.get("HOTEL_CLOCK") if has_app_context() else None
    return clock().astimezone(HOTEL_ZONE) if clock else datetime.now(HOTEL_ZONE)


def stay_error(stay, now, same_day_submitted_at=None):
    today = now.date()
    if not today <= stay.check_in <= today + timedelta(days=14):
        return "Choose a check-in date from today through 14 days ahead."
    if stay.check_out <= stay.check_in:
        return "Check-out must be after check-in."
    if stay.check_in == today:
        # A date-change request is judged by when the guest submitted it, not by
        # how late the desk approves it. New bookings pass no separate timestamp.
        submitted = same_day_submitted_at or now
        if submitted.date() == today and submitted.time() >= time(22):
            return "Same-day bookings close at 22:00 Beijing time."
    if stay.guests < 1:
        return "Enter at least one guest."
    return None


def arrival_error(expected, stay, now):
    if expected is None:
        return "Enter your expected arrival time."
    if expected < time(14, 0):
        return "Expected arrival cannot be earlier than 14:00."
    current = now.time().replace(second=0, microsecond=0)
    if stay.check_in == now.date() and expected < current:
        return "For a same-day arrival, choose a time no earlier than now."
    return None


def free_room_conditions(stay, today=None):
    return allocation.free_room_conditions(stay, today or hotel_now().date())


def nightly_rates(session, room_type, stay):
    """Nightly prices for one stay, merged into runs of equal price.

    The pricing itself lives in :mod:`app.pricing`, so search, the JSON API,
    this display grouping, the quote token and the booking allocation can never
    disagree about a night.
    """

    return group_rates(quote(session, room_type.id, stay.check_in, stay.check_out))


def total_for_rates(rates):
    return sum((rate.amount * (rate.end - rate.start).days for rate in rates), Decimal("0.00"))


def quote_signature(room_type_id, stay, rates):
    segments = []
    for rate in rates:
        amount = format(rate.amount, ".2f")
        if segments and segments[-1][2] == amount:
            segments[-1][1] = rate.end.isoformat()
        else:
            segments.append([rate.start.isoformat(), rate.end.isoformat(), amount])
    # Guest count is chosen on the confirmation page and does not affect the price,
    # so the quote is pinned to the room type, the dates and the nightly rates.
    return [room_type_id, stay.check_in.isoformat(), stay.check_out.isoformat(), segments]


def quote_token(room_type_id, stay, rates):
    return URLSafeSerializer(current_app.secret_key, salt="guest-booking-quote").dumps(
        quote_signature(room_type_id, stay, rates)
    )


def search_results(session, stay):
    whole_stay_room = exists().where(Room.room_type_id == RoomType.id, *free_room_conditions(stay))
    room_types = session.scalars(
        db.select(RoomType)
        .where(RoomType.listed.is_(True), RoomType.capacity >= stay.guests, whole_stay_room)
        .order_by(RoomType.capacity, RoomType.base_price, RoomType.id)
    ).all()
    quotes = []
    for room_type in room_types:
        rates = nightly_rates(session, room_type, stay)
        quotes.append(Quote(room_type=room_type, total=total_for_rates(rates), rates=rates))
    return quotes


def listed_room_types(session):
    return session.scalars(
        db.select(RoomType)
        .where(RoomType.listed.is_(True))
        .order_by(RoomType.capacity, RoomType.base_price, RoomType.id)
    ).all()


def customer_is_blocked(session, customer_id, at):
    return session.scalar(
        db.select(BlacklistEntry.id)
        .where(
            BlacklistEntry.customer_id == customer_id,
            BlacklistEntry.effective_at <= at,
            or_(BlacklistEntry.removed_at.is_(None), BlacklistEntry.removed_at > at),
        )
        .limit(1)
    ) is not None


def existing_booking(session, actor_id, key):
    return session.scalar(
        db.select(Booking).where(Booking.actor_user_id == actor_id, Booking.idempotency_key == key)
    )


def booking_result(booking, digest):
    if booking.request_digest != digest:
        raise BookingRejected("IDEMPOTENCY_MISMATCH", "This request key belongs to a different booking.")
    return BookingResult(booking.id, format(booking.total, ".2f"), booking.status)


def add_night(session, booking, day, rate):
    session.add_all([
        RoomNight(room_id=booking.room_id, stay_date=day, booking_id=booking.id),
        BookingPriceLine(
            booking_id=booking.id,
            stay_date=day,
            amount=rate.amount,
            price_rule_id=rate.rule_id,
        ),
    ])


def allocate_once(session, actor_id, room_type_id, stay, key, digest, note, expected_quote, expected_arrival):
    # A single booking attempt uses one transaction: re-check the actor, the quote and availability first, then write the booking, room nights and price snapshot.
    actor = session.get(User, actor_id)
    if not actor or not actor.active or actor.role != GUEST:
        raise BookingRejected("FORBIDDEN", "An active guest account is required.")

    existing = existing_booking(session, actor_id, key)
    if existing:
        return booking_result(existing, digest)

    customer = session.scalar(
        db.select(Customer).where(Customer.user_id == actor_id).with_for_update(read=True)
    )
    existing = existing_booking(session, actor_id, key)
    if existing:
        return booking_result(existing, digest)
    if not customer or customer_is_blocked(session, customer.id, utc_now()):
        raise BookingRejected("FORBIDDEN", "This customer cannot make a new booking.")

    room_type = session.scalar(
        db.select(RoomType).where(RoomType.id == room_type_id).with_for_update(read=True)
    )
    existing = existing_booking(session, actor_id, key)
    if existing:
        return booking_result(existing, digest)
    if not room_type or not room_type.listed or room_type.capacity < stay.guests:
        raise BookingRejected("SOLD_OUT", "The room type is unavailable for this stay.")

    rates = nightly_rates(session, room_type, stay)

    room = allocation.select_room(session, room_type_id, stay, hotel_now().date())
    existing = existing_booking(session, actor_id, key)
    if existing:
        return booking_result(existing, digest)
    if room is None:
        raise BookingRejected("SOLD_OUT", "No single room covers the entire stay.")
    if expected_quote is not None and expected_quote != quote_signature(room_type_id, stay, rates):
        total = format(total_for_rates(rates), ",.2f")
        raise BookingRejected("PRICE_CHANGED", f"The price changed to ¥{total}. Review the updated quote and book again.")
    booking = Booking(
        actor_user_id=actor_id,
        customer_id=customer.id,
        room_type_id=room_type_id,
        room_id=room.id,
        check_in=stay.check_in,
        check_out=stay.check_out,
        guests=stay.guests,
        total=total_for_rates(rates),
        idempotency_key=key,
        request_digest=digest,
        note=note,
        expected_arrival=expected_arrival,
        cancel_by=deadline_for(stay.check_in),
    )
    session.add(booking)
    session.flush()
    for rate in rates:
        day = rate.start
        while day < rate.end:
            add_night(session, booking, day, rate)
            day += timedelta(days=1)
    allocation.record_assignment(room)
    record_audit(session, actor_id, "create_booking", "booking", booking.id,
                 details={"source": "guest_portal", "confirmation": "automatic"})
    return booking_result(booking, digest)


def create_booking(
    actor_id, room_type_id, stay, idempotency_key, note=None, *,
    confirmed_quote=None, expected_arrival=None,
):
    # Retry only contention errors such as deadlocks and lock timeouts, a limited number of times; each attempt uses a fresh Session, while business rejections return their reason immediately.
    now = hotel_now()
    error = stay_error(stay, now)
    if error:
        raise BookingRejected("INVALID_REQUEST", error)
    error = arrival_error(expected_arrival, stay, now)
    if error:
        raise BookingRejected("INVALID_REQUEST", error)

    note = (note or "").strip() or None
    if note is not None and len(note) > 100:
        raise BookingRejected("INVALID_REQUEST", "The note must be 100 characters or fewer.")

    try:
        key = str(UUID(str(idempotency_key)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise BookingRejected("INVALID_REQUEST", "A request key is required.") from exc

    expected_quote = None
    arrival_text = expected_arrival.isoformat() if expected_arrival else ""
    digest_fields = (
        f"{room_type_id}|{stay.check_in}|{stay.check_out}|{stay.guests}|"
        f"{note or ''}|{arrival_text}"
    )
    if confirmed_quote is not None:
        try:
            expected_quote = URLSafeSerializer(current_app.secret_key, salt="guest-booking-quote").loads(confirmed_quote)
        except BadData as exc:
            raise BookingRejected("INVALID_REQUEST", "Search again to confirm a current quote.") from exc
        digest_fields += "|" + confirmed_quote
    digest = sha256(digest_fields.encode()).hexdigest()
    engine = db.engine.execution_options(isolation_level="READ COMMITTED")

    for attempt in range(3):
        try:
            with Session(engine) as session, session.begin():
                result = allocate_once(
                    session, actor_id, room_type_id, stay, key, digest, note,
                    expected_quote, expected_arrival,
                )
        except IntegrityError as exc:
            if not exc.orig.args or exc.orig.args[0] != 1062:
                raise
            with Session(engine) as session:
                existing = existing_booking(session, actor_id, key)
                if existing:
                    return booking_result(existing, digest)
            if "uq_room_night" not in str(exc.orig):
                raise
        except allocation.AllocationRetry:
            pass
        except OperationalError as exc:
            if not exc.orig.args or exc.orig.args[0] not in (1205, 1213):
                raise
        else:
            return result
        if attempt < 2:
            sleep(0.02 * (attempt + 1))

    raise BookingRejected("BUSY_RETRY", "The rooms are busy. Please try the same booking again.")


def update_booking_note(actor_id, booking_id, note):
    note = (note or "").strip() or None
    if note is not None and len(note) > 100:
        raise BookingRejected("INVALID_REQUEST", "The note must be 100 characters or fewer.")

    with Session(db.engine) as session, session.begin():
        booking = session.scalar(
            db.select(Booking)
            .where(
                Booking.id == booking_id,
                Booking.customer.has(Customer.user_id == actor_id),
            )
            .options(lazyload("*"))
            .with_for_update()
        )
        if booking is None:
            raise BookingRejected("NOT_FOUND", "This booking could not be found.")
        if booking.status not in ("confirmed", "checked_in"):
            raise BookingRejected("STATE_CONFLICT", "This booking's note is now read-only.")
        previous = booking.note
        booking.note = note
        record_audit(
            session, actor_id, "update_note", "booking", booking.id,
            details={"previous": previous, "note": note},
        )
        return booking.id


def create_guest_request(actor_id, booking_id, kind, target, reason):
    # Requests are queued first and must not change the original booking here; changes are applied only after approval.
    reason = (reason or "").strip()
    if kind not in {"room_type", "dates", "extend", "cancel"}:
        raise BookingRejected("INVALID_REQUEST", "Choose a valid request type.")
    if not 1 <= len(reason) <= 240:
        raise BookingRejected("INVALID_REQUEST", "Enter a reason of 240 characters or fewer.")

    now = hotel_now()
    with Session(db.engine) as session, session.begin():
        booking = session.scalar(
            db.select(Booking)
            .where(
                Booking.id == booking_id,
                Booking.customer.has(Customer.user_id == actor_id),
            )
            .options(lazyload("*"))
            .with_for_update()
        )
        if booking is None:
            raise BookingRejected("NOT_FOUND", "This booking could not be found.")
        if session.scalar(
            db.select(BookingRequest.id)
            .where(BookingRequest.booking_id == booking.id, BookingRequest.status == "pending")
            .limit(1)
        ):
            raise BookingRejected("REQUEST_PENDING", "You already have a pending request for this booking.")

        clean_target = {}
        if kind in {"room_type", "dates"}:
            if booking.status != "confirmed" or booking.checked_in_at is not None:
                raise BookingRejected("STATE_CONFLICT", "This request is only available before arrival.")
        elif kind == "cancel":
            if booking.status != "confirmed" or booking.checked_in_at is not None:
                raise BookingRejected("STATE_CONFLICT", "A checked-in booking cannot be cancelled online.")
            # A request submitted after the deadline is still recorded. The desk sees
            # it as a late cancellation and only a manager can approve it.
        elif kind == "extend":
            if booking.status not in ("confirmed", "checked_in"):
                raise BookingRejected("STATE_CONFLICT", "This booking can no longer be extended.")
            if customer_is_blocked(session, booking.customer_id, utc_now()):
                raise BookingRejected(
                    "FORBIDDEN", "This guest is blacklisted, so the stay cannot be extended."
                )

        if kind == "room_type":
            try:
                target_id = int(target.get("room_type_id"))
            except (TypeError, ValueError):
                raise BookingRejected("INVALID_REQUEST", "Choose a room type.")
            room_type = session.get(RoomType, target_id)
            if (
                room_type is None
                or not room_type.listed
                or room_type.capacity < booking.guests
                or room_type.id == booking.room_type_id
            ):
                raise BookingRejected("INVALID_REQUEST", "Choose a different, available room type.")
            clean_target = {"room_type_id": room_type.id}
        elif kind == "dates":
            try:
                check_in = date.fromisoformat(str(target.get("check_in")))
                check_out = date.fromisoformat(str(target.get("check_out")))
            except (TypeError, ValueError):
                raise BookingRejected("INVALID_REQUEST", "Enter valid new dates.")
            stay = Stay(check_in, check_out, booking.guests)
            error = stay_error(stay, now)
            if error:
                raise BookingRejected("INVALID_REQUEST", error)
            if (check_in, check_out) == (booking.check_in, booking.check_out):
                raise BookingRejected("INVALID_REQUEST", "The new dates are the same as the current dates.")
            clean_target = {"check_in": check_in.isoformat(), "check_out": check_out.isoformat()}
        elif kind == "extend":
            try:
                new_check_out = date.fromisoformat(str(target.get("check_out")))
            except (TypeError, ValueError):
                raise BookingRejected("INVALID_REQUEST", "Enter a valid new check-out date.")
            if new_check_out <= booking.check_out:
                raise BookingRejected("INVALID_REQUEST", "The new check-out must be later than the current one.")
            added = Stay(booking.check_out, new_check_out, booking.guests)
            room_is_free = session.scalar(
                db.select(Room.id)
                .where(Room.id == booking.room_id, *free_room_conditions(added))
            )
            if room_is_free is None:
                raise BookingRejected("SOLD_OUT", "The room is not free for the added nights.")
            clean_target = {"check_out": new_check_out.isoformat()}

        request = BookingRequest(
            booking_id=booking.id,
            kind=kind,
            target=clean_target,
            reason=reason,
            submitted_by=actor_id,
            submitted_at=utc_now(),
            status="pending",
        )
        session.add(request)
        session.flush()
        record_audit(
            session, actor_id, "submit_request", "booking_request", request.id,
            details={"booking_id": booking.id, "kind": kind, "target": clean_target},
        )
        return request.id


def withdraw_guest_request(actor_id, booking_id, request_id):
    # Lock the booking before the request, matching the order used by approval and check-out, to reduce lock contention.
    """Let a guest pull back a request the front desk has not decided yet.

    The booking itself never changed while the request was pending, so withdrawing
    only moves the request row; nothing is written to the booking.
    """

    with Session(db.engine) as session, session.begin():
        # Request decisions and terminal actions take the booking lock first.
        owned = session.scalar(db.select(Booking).where(
            Booking.id == booking_id, Booking.customer.has(Customer.user_id == actor_id),
        ).options(lazyload("*")).with_for_update())
        if owned is None:
            raise BookingRejected("NOT_FOUND", "This request could not be found.")
        request = session.scalar(
            db.select(BookingRequest)
            .where(
                BookingRequest.id == request_id,
                BookingRequest.booking_id == booking_id,
            )
            .options(lazyload("*"))
            .with_for_update()
        )
        if request is None:
            raise BookingRejected("NOT_FOUND", "This request could not be found.")
        if request.status != "pending":
            raise BookingRejected(
                "REQUEST_HANDLED",
                "This request has already been handled. Refresh the page to see the answer.",
            )
        request.status = "withdrawn"
        request.handled_at = utc_now()
        request.comment = "Withdrawn by the guest"
        record_audit(
            session, actor_id, "withdraw_request", "booking_request", request.id,
            details={"booking_id": booking_id, "kind": request.kind},
        )
        return request.id


def get_booking(session, booking_id, user_id):
    return session.scalar(
        db.select(Booking).where(Booking.id == booking_id, Booking.customer.has(Customer.user_id == user_id))
    )


def recent_bookings(session, user_id, limit=3):
    return session.scalars(
        db.select(Booking)
        .where(Booking.customer.has(Customer.user_id == user_id))
        .order_by(Booking.created_at.desc(), Booking.id.desc())
        .limit(limit)
    ).all()


def refundable_amount(session, booking_id):
    balance = session.scalar(
        select(func.sum(case((PaymentRecord.kind == "payment", PaymentRecord.amount), else_=-PaymentRecord.amount)))
        .where(PaymentRecord.booking_id == booking_id, PaymentRecord.result == "success")
    )
    return max(balance or Decimal("0.00"), Decimal("0.00"))


def deadline_for(check_in):
    """The free-cancellation deadline that a stay starting on ``check_in`` gets."""
    return datetime.combine(check_in - timedelta(days=1), time(18))


def cancellation_deadline(booking):
    # The snapshot is the contract. Only the fallback keeps bookings created
    # before the snapshot column usable.
    return booking.cancel_by or deadline_for(booking.check_in)


def close_pending_requests(session, booking, actor_id, reason, *, exclude_request_id=None, handled_at=None):
    # The caller must already hold the booking lock; when a booking ends, close the remaining pending requests as well so the work queue keeps no stale items.
    """The caller holds Booking FOR UPDATE, as do request decisions/withdrawal."""
    statement = select(BookingRequest).where(
        BookingRequest.booking_id == booking.id, BookingRequest.status == "pending",
    )
    if exclude_request_id is not None:
        statement = statement.where(BookingRequest.id != exclude_request_id)
    pending = session.scalars(statement.order_by(BookingRequest.id).with_for_update()).all()
    for row in pending:
        row.status = "closed"
        row.handled_by = actor_id
        row.handled_at = handled_at or utc_now()
        row.comment = reason
        record_audit(session, actor_id, "close_request", "booking_request", row.id,
                     reason=reason, details={"booking_id": booking.id, "status": "closed"})


def cancel_confirmed_booking(session, actor_id, booking_id, source, reason, now):
    # Front-desk flows that write payment records must take the same booking lock.
    # Cancelling, releasing room nights, simulating the refund and closing requests must all happen in the same transaction.
    booking = session.get(Booking, booking_id, options=(lazyload("*"),), with_for_update=True)
    if booking is None:
        raise BookingRejected("NOT_FOUND", "This booking could not be found.")
    if booking.status not in ("confirmed", "no_show") or booking.checked_in_at is not None:
        raise BookingRejected("STATE_CONFLICT", "Only a confirmed or no-show booking that has not checked in can be cancelled here.")
    reason = (reason or "").strip()
    if source not in {"exception", "hotel"} or not 1 <= len(reason) <= 240:
        raise BookingRejected("INVALID_REQUEST", "Choose a cancellation type and enter a reason.")
    if source == "exception" and now.replace(tzinfo=None) <= cancellation_deadline(booking):
        raise BookingRejected("STATE_CONFLICT", "The normal cancellation window is still open.")
    session.get(Room, booking.room_id, with_for_update=True)
    cancelled_at = now.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    refund = refundable_amount(session, booking.id)
    if refund > 0:
        session.add(PaymentRecord(
            booking_id=booking.id, kind="refund", amount=refund, actor_user_id=actor_id,
            occurred_at=cancelled_at, reference=f"refund-{uuid4()}",
        ))
    session.execute(delete(RoomNight).where(RoomNight.booking_id == booking.id))
    close_pending_requests(session, booking, actor_id, "Closed because the booking was cancelled.",
                           handled_at=cancelled_at)
    previous_status = booking.status
    booking.status = "cancelled"
    record_audit(
        session, actor_id, "cancel_booking", "booking", booking.id, reason=reason,
        details={
            "source": source, "previous_status": previous_status, "status": "cancelled",
            "room_id": booking.room_id, "check_in": booking.check_in.isoformat(),
            "check_out": booking.check_out.isoformat(), "simulated_refund": format(refund, ".2f"),
        },
    )
    return refund
