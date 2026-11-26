# Front-desk business services: arrivals, check-out, walk-in bookings, guest contact, maintenance and request approval; every function uses the same transaction supplied by the caller.
"""Front-desk operations: arrivals, check-in, check-out, payments, blocks, requests.

Every write runs in the caller's transaction, so a rule failure leaves the
booking, its room nights, its payments and its requests exactly as they were.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import re
from uuid import UUID, uuid4

from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from zoneinfo import ZoneInfo
from sqlalchemy.orm import lazyload
from werkzeug.security import check_password_hash, generate_password_hash

from . import allocation
from .audit import record_audit
from .booking import (
    Stay,
    add_night,
    arrival_error,
    cancellation_deadline,
    close_pending_requests,
    customer_is_blocked,
    deadline_for,
    free_room_conditions,
    hotel_now,
    nightly_rates,
    refundable_amount,
    stay_error,
    total_for_rates,
)
from .extensions import db
from .models import (
    MANAGER,
    Booking,
    BookingPriceLine,
    BookingRequest,
    Customer,
    CustomerPhoneLock,
    PaymentRecord,
    Room,
    RoomBlock,
    RoomNight,
    RoomType,
    STAFF,
    User,
    utc_now,
)


CONFIRMED = "confirmed"
CHECKED_IN = "checked_in"
CHECKED_OUT = "checked_out"
CANCELLED = "cancelled"
NO_SHOW = "no_show"

# House rules: check-in opens at 14:00, standard check-out is before 12:00.
CHECK_IN_FROM = time(14, 0)
CHECK_OUT_BY = time(12, 0)


class DeskError(Exception):
    """A rule the desk must explain to the receptionist."""


class ExistingCustomerRequired(DeskError):
    def __init__(self, phone):
        super().__init__("This phone already belongs to a guest record. Select the existing guest below.")
        self.phone = phone


def change_own_password(session, actor_id, current_password, new_password):
    # Only the acting user's own password may be changed, and the old password is checked first; the audit records the action but never the password itself.
    actor = session.get(User, actor_id, with_for_update=True, populate_existing=True)
    if actor is None or not actor.active or actor.role not in (STAFF, MANAGER):
        raise DeskError("An active front-desk account is required.")
    if not check_password_hash(actor.password_hash, current_password):
        raise DeskError("The current password is incorrect.")
    actor.password_hash = generate_password_hash(new_password)
    record_audit(session, actor.id, "change_password", "user", actor.id)


def paid_total(session, booking_id):
    return refundable_amount(session, booking_id)


def paid_totals(session, booking_ids):
    """Net collected per booking, in one query, for the order list."""
    booking_ids = list(booking_ids)
    if not booking_ids:
        return {}
    rows = session.execute(
        select(
            PaymentRecord.booking_id,
            func.sum(
                case(
                    (PaymentRecord.kind == "payment", PaymentRecord.amount),
                    else_=-PaymentRecord.amount,
                )
            ),
        )
        .where(
            PaymentRecord.booking_id.in_(booking_ids),
            PaymentRecord.result == "success",
        )
        .group_by(PaymentRecord.booking_id)
    ).all()
    totals = {
        booking_id: max(total or Decimal("0.00"), Decimal("0.00"))
        for booking_id, total in rows
    }
    for booking_id in booking_ids:
        totals.setdefault(booking_id, Decimal("0.00"))
    return totals


def _locked_booking(session, booking_id):
    # Reading the booking takes an exclusive database lock; later checks and writes must use the latest state protected by that lock.
    booking = session.get(
        Booking, booking_id, options=(lazyload("*"),),
        with_for_update=True, populate_existing=True,
    )
    if booking is None:
        raise DeskError("This booking could not be found.")
    return booking


def _request_key(key):
    if not key:
        return None
    try:
        return str(UUID(str(key)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise DeskError("The payment form expired. Reload the page and try again.") from exc


def _existing_payment(session, actor_id, key):
    return session.scalar(
        select(PaymentRecord).where(
            PaymentRecord.actor_user_id == actor_id,
            PaymentRecord.idempotency_key == key,
        )
    )


def record_payment(session, booking, actor_id, amount=None, idempotency_key=None):
    # Lock the booking before reading the balance. Two receptionists submitting at
    # the same time then serialise instead of both seeing the old paid total.
    # Lock the booking first, then check the idempotency key and the outstanding balance, so neither double clicks nor overpayment are possible.
    booking = _locked_booking(session, booking.id)
    key = _request_key(idempotency_key)
    if key:
        existing = _existing_payment(session, actor_id, key)
        if existing is not None:
            if existing.booking_id != booking.id or existing.kind != "payment":
                raise DeskError("This request key was already used for another action.")
            return existing
    if booking.status in (CANCELLED, CHECKED_OUT):
        raise DeskError("This booking can no longer take a payment.")
    due = booking.total - paid_total(session, booking.id)
    if due <= 0:
        raise DeskError("This booking is already paid in full.")
    amount = due if amount is None else Decimal(amount)
    if amount <= 0:
        raise DeskError("Enter a payment greater than zero.")
    if amount > due:
        raise DeskError(f"Only ¥{due:,.2f} is outstanding on this booking.")
    payment = PaymentRecord(
        booking_id=booking.id,
        kind="payment",
        amount=amount,
        actor_user_id=actor_id,
        result="success",
        reference=f"pay-{uuid4()}",
        idempotency_key=key,
    )
    session.add(payment)
    record_audit(session, actor_id, "record_payment", "booking", booking.id,
                 details={"amount": format(amount, ".2f")})
    return payment


def record_refund(session, booking, actor_id, amount=None, idempotency_key=None):
    # A refund cannot exceed the amount still unreturned; the amount and the audit record stay in the same transaction as the booking.
    """Return simulated money to the guest, never more than was collected."""
    booking = _locked_booking(session, booking.id)
    key = _request_key(idempotency_key)
    if key:
        existing = _existing_payment(session, actor_id, key)
        if existing is not None:
            if existing.booking_id != booking.id or existing.kind != "refund":
                raise DeskError("This request key was already used for another action.")
            return existing
    if booking.status not in (CANCELLED, CHECKED_OUT):
        raise DeskError("A refund is recorded after checkout or cancellation.")
    available = paid_total(session, booking.id)
    if available <= 0:
        raise DeskError("Nothing has been collected on this booking, so there is nothing to refund.")
    amount = available if amount is None else Decimal(amount)
    if amount <= 0:
        raise DeskError("Enter a refund greater than zero.")
    if amount > available:
        raise DeskError(
            f"Refunds cannot exceed payments received: only ¥{available:,.2f} is refundable."
        )
    payment = PaymentRecord(
        booking_id=booking.id,
        kind="refund",
        amount=amount,
        actor_user_id=actor_id,
        result="success",
        reference=f"refund-{uuid4()}",
        idempotency_key=key,
    )
    session.add(payment)
    record_audit(session, actor_id, "record_refund", "booking", booking.id,
                 details={"amount": format(amount, ".2f"),
                          "net_collected_before": format(available, ".2f")})
    return payment


def check_in_issues(session, booking, now):
    # Lists the pre-check-in checks in one place; the page uses them for explanation, and the real check-in runs them again.
    """The checks the panel shows, as (label, ok, detail)."""
    paid = paid_total(session, booking.id)
    blocked = session.scalar(
        select(RoomBlock.id)
        .where(
            RoomBlock.room_id == booking.room_id,
            RoomBlock.effective.is_(True),
            RoomBlock.start_date < booking.check_out,
            RoomBlock.end_date > booking.check_in,
        )
        .limit(1)
    )
    return [
        ("Booking is confirmed", booking.status == CONFIRMED,
         f"Status: {booking.status.replace('_', ' ')}"),
        ("Arrival date is today", booking.check_in == now.date(),
         f"Arrival {booking.check_in:%d %b %Y}"),
        ("Check-in window is open (from 14:00)", now.time() >= CHECK_IN_FROM,
         f"Now {now:%H:%M}, check-in opens at 14:00"),
        ("Room has no maintenance block for this stay", blocked is None,
         f"Room {booking.room.number}" if blocked is None else "A block covers this stay"),
        ("Room is cleaned and ready", booking.room.housekeeping == "clean",
         f"Room {booking.room.number} is marked {booking.room.housekeeping}"),
        ("Simulated payment recorded", paid >= booking.total,
         f"Paid ¥{paid:,.2f} of ¥{booking.total:,.2f}"),
    ]


def check_in(session, booking_id, actor_id, now):
    booking = session.get(
        Booking, booking_id, options=(lazyload("*"),), with_for_update=True
    )
    if booking is None:
        raise DeskError("This booking could not be found.")
    if booking.status == CHECKED_IN:
        raise DeskError("This booking is already checked in.")
    if booking.status != CONFIRMED:
        raise DeskError("Only a confirmed booking can be checked in.")
    failed = [issue for issue in check_in_issues(session, booking, now) if not issue[1]]
    if failed:
        label, _, detail = failed[0]
        raise DeskError(f"{label}: {detail}.")
    booking.status = CHECKED_IN
    booking.checked_in_at = utc_now()
    record_audit(session, actor_id, "check_in", "booking", booking.id,
                 details={"room": booking.room.number,
                          "arrival": booking.check_in.isoformat()})
    return booking


def check_out(session, booking_id, actor_id, now):
    # Records the actual departure time, releases unused room nights and marks the room dirty, while closing any unfinished requests.
    booking = session.get(
        Booking, booking_id, options=(lazyload("*"),), with_for_update=True
    )
    if booking is None:
        raise DeskError("This booking could not be found.")
    if booking.status != CHECKED_IN:
        raise DeskError("Only an in-house booking can be checked out.")
    today = now.date()
    planned = booking.check_out
    late = today == planned and now.time() > CHECK_OUT_BY
    overdue = today > planned
    early = today < planned
    booking.status = CHECKED_OUT
    booking.checked_out_at = utc_now()
    close_pending_requests(session, booking, actor_id, "Closed because the guest checked out.")
    booking.room.housekeeping = "dirty"
    if early:
        # The guest left before the booked departure: release the unused nights so the
        # room is sellable again. The agreed price stays exactly as booked.
        session.execute(db.delete(RoomNight).where(
            RoomNight.booking_id == booking.id, RoomNight.stay_date >= today))
        session.flush()
        # The booked stay stays on the record (the guest had reserved it); only the
        # unused nights are released, and the real departure time is recorded above.
    record_audit(session, actor_id, "check_out", "booking", booking.id,
                 details={"room": booking.room.number,
                          "planned_departure": planned.isoformat(),
                          "departure": today.isoformat(),
                          "late": late, "early": early, "overdue": overdue,
                          "checked_out_at": booking.checked_out_at.isoformat()})
    return {"late": late, "early": early, "overdue": overdue}


def desk_today(session, now):
    today = now.date()
    arrivals = session.scalars(
        select(Booking)
        .where(Booking.check_in == today, Booking.status == CONFIRMED,
               Booking.checked_in_at.is_(None))
        .order_by(Booking.expected_arrival.is_(None), Booking.expected_arrival, Booking.id)
    ).all()
    in_house = session.scalars(
        select(Booking).where(Booking.status == CHECKED_IN).order_by(Booking.room_id)
    ).all()
    departures = session.scalars(
        select(Booking)
        .where(Booking.status == CHECKED_IN, Booking.check_out <= today)
        .order_by(Booking.check_out, Booking.id)
    ).all()
    return arrivals, in_house, departures


def room_board(session, start, days=4, room_type_id=None, room_query=None):
    end = start + timedelta(days=days)
    # Only rooms in service on the first displayed night belong on the desk board.
    # Retired rooms keep their history but must not inflate the inventory count.
    room_stmt = select(Room).where(
        Room.operational_from <= start,
        or_(Room.operational_until.is_(None), Room.operational_until > start),
    )
    if room_type_id:
        room_stmt = room_stmt.where(Room.room_type_id == room_type_id)
    if room_query:
        wanted = room_query.strip()
        exact = session.scalars(select(Room.id).where(Room.number == wanted)).all()
        if exact:
            room_stmt = room_stmt.where(Room.id.in_(exact))
        else:
            room_stmt = room_stmt.where(Room.number.like(f"%{wanted}%"))
    rooms = session.scalars(room_stmt.order_by(Room.number)).all()
    nights = session.execute(
        select(RoomNight.room_id, RoomNight.stay_date, Booking)
        .join(Booking, Booking.id == RoomNight.booking_id)
        .where(RoomNight.stay_date >= start, RoomNight.stay_date < end,
               Booking.status.in_((CONFIRMED, CHECKED_IN)))
    ).all()
    blocks = session.scalars(
        select(RoomBlock).where(RoomBlock.effective.is_(True),
                                RoomBlock.start_date < end, RoomBlock.end_date > start)
    ).all()
    departing = session.scalars(
        select(Booking).where(
            Booking.status == CHECKED_IN,
            Booking.check_in < end,
        )
    ).all()
    by_cell = {(room_id, stay): booking for room_id, stay, booking in nights}
    staying = {booking.room_id: booking for booking in departing}
    today = hotel_now().date()
    board = []
    for room in rooms:
        cells = []
        for offset in range(days):
            day = start + timedelta(days=offset)
            booking = by_cell.get((room.id, day))
            block = next(
                (item for item in blocks
                 if item.room_id == room.id and item.start_date <= day < item.end_date),
                None,
            )
            if block is not None:
                state = "blocked"
            elif booking is not None:
                # A night belongs to a checked-in guest once they have arrived, so the
                # arrival day flips to "in house"; future nights that have not arrived
                # are "reserved" rather than "in house".
                if booking.status == CHECKED_IN:
                    state = "in_house"
                elif booking.check_in == day:
                    state = "arriving"
                else:
                    state = "reserved"
            elif (active := staying.get(room.id)) is not None and active.check_in <= day:
                # The guest is still physically in the room after the last night. On
                # the departure date this is "departing"; past it the stay is overdue
                # and the room must not be sold again until checkout.
                booking = active
                state = "departing" if active.check_out == day else "in_house"
            elif day == today and room.housekeeping == "dirty":
                state = "dirty"
            else:
                state = "free"
            cells.append({"date": day, "state": state, "booking": booking, "block": block})
        board.append({"room": room, "cells": cells})
    return board


def pending_requests(session):
    return session.scalars(
        select(BookingRequest)
        .where(BookingRequest.status == "pending")
        .order_by(BookingRequest.submitted_at, BookingRequest.id)
    ).all()


def maintenance_conflicts(session, room_id, start, end):
    # Besides bookings whose dates overlap, in-house guests who are already past check-out also count as conflicts.
    overdue = (Booking.status == CHECKED_IN) & (Booking.check_out <= hotel_now().date())
    return session.scalars(select(Booking).where(
        Booking.room_id == room_id,
        Booking.status.in_((CONFIRMED, CHECKED_IN)),
        Booking.check_in < end,
        or_(Booking.check_out > start, overdue),
    ).order_by(Booking.check_in, Booking.id)).all()


def create_block(session, room_id, start, end, reason, actor_id):
    # Maintenance never overwrites or deletes existing bookings; it only records the block and returns the conflicts for staff or a manager to resolve.
    if end <= start:
        raise DeskError("The block must end after it starts.")
    reason = (reason or "").strip()
    if not reason:
        raise DeskError("Give a reason for the block.")
    room = session.get(Room, room_id, with_for_update=True)
    if room is None:
        raise DeskError("Choose a room.")
    block = RoomBlock(room_id=room.id, start_date=start, end_date=end, reason=reason,
                      created_by_id=actor_id)
    session.add(block)
    session.flush()
    conflicts = maintenance_conflicts(session, room.id, start, end)
    record_audit(session, actor_id, "create_block", "room_block", block.id, reason=reason,
                 details={"room": room.number, "from": start.isoformat(), "to": end.isoformat(),
                          "operator": actor_id,
                          "conflicts": [conflict.id for conflict in conflicts]})
    return block, conflicts


def cancel_block(session, block_id, actor_id, reason=None):
    """Release a maintenance block; the room becomes sellable again."""
    block = session.get(RoomBlock, block_id, with_for_update=True)
    if block is None:
        raise DeskError("This block could not be found.")
    if not block.effective:
        raise DeskError("This block is already cancelled.")
    block.effective = False
    record_audit(session, actor_id, "cancel_block", "room_block", block.id,
                 reason=(reason or "").strip() or "Desk released the room",
                 details={"room": block.room.number,
                          "from": block.start_date.isoformat(),
                          "to": block.end_date.isoformat()})
    return block

def mark_room_clean(session, room_id, actor_id):
    """Housekeeping has finished: the room may be sold or checked into again."""
    room = session.get(Room, room_id, with_for_update=True)
    if room is None:
        raise DeskError("This room could not be found.")
    if room.housekeeping == "clean":
        raise DeskError("This room is already marked clean.")
    room.housekeeping = "clean"
    record_audit(session, actor_id, "mark_room_clean", "room", room.id,
                 details={"room": room.number})
    return room


def allocation_room_type(session, room_type_id, guests, *, original_type_id=None):
    for type_id in sorted({room_type_id, original_type_id or room_type_id}):
        session.get(RoomType, type_id, with_for_update={"read": True}, populate_existing=True)
    room_type = session.get(RoomType, room_type_id)
    if room_type is None or not room_type.listed:
        raise DeskError("Choose a listed room type.")
    if room_type.capacity < guests:
        raise DeskError("The room type is too small for that party.")
    return room_type


def reassign(session, booking_id, actor_id, reason, room_type_id=None, today=None):
    booking = session.get(Booking, booking_id, options=(lazyload("*"),), with_for_update=True)
    if booking is None:
        raise DeskError("This booking could not be found.")
    if booking.status == CHECKED_IN:
        raise DeskError("An in-house guest is not moved in the system. Use a room move at the desk only after checking out.")
    if booking.status != CONFIRMED:
        raise DeskError("Only a booking that has not arrived yet can be reassigned.")
    reason = (reason or "").strip()
    if not reason:
        raise DeskError("Give a reason for the reassignment.")
    stay = Stay(booking.check_in, booking.check_out, booking.guests)
    target_type_id = room_type_id or booking.room_type_id
    if target_type_id != booking.room_type_id:
        raise DeskError("A maintenance move must keep the same room type.")
    room_type = allocation_room_type(session, target_type_id, stay.guests, original_type_id=booking.room_type_id)
    old_room = booking.room.number
    target_room = allocation.select_room(
        session, target_type_id, stay, today or hotel_now().date(),
        ignore_booking_id=booking.id, exclude_room_ids=(booking.room_id,),
        original_room_id=booking.room_id,
    )
    if target_room is None:
        raise DeskError("No other room of this type covers the stay. Ask the manager to cancel.")
    session.execute(db.delete(RoomNight).where(RoomNight.booking_id == booking.id))
    booking.room_id = target_room.id
    booking.room = target_room
    booking.room_type_id = target_type_id
    booking.room_type = room_type
    for night in range(booking.nights):
        session.add(RoomNight(room_id=target_room.id,
                              stay_date=booking.check_in + timedelta(days=night),
                              booking_id=booking.id))
    allocation.record_assignment(target_room)
    session.flush()
    record_audit(session, actor_id, "reassign", "booking", booking.id, reason=reason,
                 details={"from": old_room,
                          "to": target_room.number})
    return booking


def _reprice(session, booking, stay, *, keep_prices=False):
    """Rebuild the nightly price lines, optionally keeping unchanged nights.

    A date change keeps the confirmed amount for every night whose calendar date
    is still in the stay; only new or moved nights take the current rate. A room
    type change starts from the current rates because the product changed.
    """
    old_rows = session.execute(
        select(
            BookingPriceLine.stay_date,
            BookingPriceLine.amount,
            BookingPriceLine.price_rule_id,
        ).where(BookingPriceLine.booking_id == booking.id)
    ).all()
    old_by_date = {stay_date: (amount, rule_id) for stay_date, amount, rule_id in old_rows}
    session.execute(db.delete(BookingPriceLine).where(BookingPriceLine.booking_id == booking.id))
    session.flush()
    rates = nightly_rates(session, booking.room_type, stay)
    total = Decimal("0.00")
    for rate in rates:
        day = rate.start
        while day < rate.end:
            if keep_prices and day in old_by_date:
                amount, rule_id = old_by_date[day]
            else:
                amount, rule_id = rate.amount, rate.rule_id
            session.add(BookingPriceLine(booking_id=booking.id, stay_date=day,
                                         amount=amount, price_rule_id=rule_id))
            total += amount
            day += timedelta(days=1)
    booking.total = total
    return total


def _settle_price_difference(session, booking, old_total, actor_id, request_id=None):
    """Record the cash difference after a re-price, so the ledger matches the total."""
    delta = booking.total - old_total
    if delta == 0:
        return Decimal("0.00")
    if delta > 0:
        paid = paid_total(session, booking.id)
        if paid <= 0:
            # C04/M02/AC15: an unpaid booking only changes its amount due. There is
            # no payment basis for a simulated receipt.
            record_audit(session, actor_id, "settle_price_difference", "booking", booking.id,
                         details={"direction": "due_only",
                                  "amount": format(delta, ".2f"),
                                  "old_total": format(old_total, ".2f"),
                                  "new_total": format(booking.total, ".2f")})
            return Decimal("0.00")
        session.add(PaymentRecord(
            booking_id=booking.id, kind="payment", amount=delta, actor_user_id=actor_id,
            result="success", reference=f"pay-{uuid4()}", request_id=request_id,
        ))
        record_audit(session, actor_id, "settle_price_difference", "booking", booking.id,
                     details={"direction": "charge",
                              "amount": format(delta, ".2f"),
                              "old_total": format(old_total, ".2f"),
                              "new_total": format(booking.total, ".2f")})
        return delta
    refund = min(-delta, paid_total(session, booking.id))
    if refund > 0:
        session.add(PaymentRecord(
            booking_id=booking.id, kind="refund", amount=refund, actor_user_id=actor_id,
            result="success", reference=f"refund-{uuid4()}", request_id=request_id,
        ))
        record_audit(session, actor_id, "settle_price_difference", "booking", booking.id,
                     details={"direction": "refund",
                              "amount": format(refund, ".2f"),
                              "old_total": format(old_total, ".2f"),
                              "new_total": format(booking.total, ".2f")})
    return -refund


def _rehouse(session, booking, stay, room_type_id, today=None):
    if booking.status != CONFIRMED or booking.checked_in_at is not None:
        raise DeskError("Only a confirmed booking that has not arrived can change rooms or dates.")
    old_total = booking.total
    kept_prices = room_type_id == booking.room_type_id
    room_type = allocation_room_type(
        session, room_type_id, stay.guests, original_type_id=booking.room_type_id,
    )
    target_room = allocation.select_room(
        session, room_type_id, stay, today or hotel_now().date(),
        ignore_booking_id=booking.id, original_room_id=booking.room_id,
    )
    if target_room is None:
        raise DeskError("No room covers the requested stay. The booking is unchanged.")
    session.execute(db.delete(RoomNight).where(RoomNight.booking_id == booking.id))
    session.flush()
    booking.room_id = target_room.id
    booking.room = target_room
    booking.check_in, booking.check_out = stay.check_in, stay.check_out
    booking.room_type_id = room_type_id
    booking.room_type = room_type
    for night in range((stay.check_out - stay.check_in).days):
        session.add(RoomNight(room_id=target_room.id,
                              stay_date=stay.check_in + timedelta(days=night),
                              booking_id=booking.id))
    allocation.record_assignment(target_room)
    session.flush()
    _reprice(session, booking, stay, keep_prices=kept_prices)
    return old_total


def locked_request(session, request_id):
    # Use one lock order with checkout, no-show, cancellation and guest withdrawal.
    # Always lock the Booking first and then the BookingRequest; once the locks are held, re-check that the request is still pending.
    booking_id = session.scalar(select(BookingRequest.booking_id).where(BookingRequest.id == request_id))
    if booking_id is None:
        raise DeskError("This request could not be found.")
    booking = _locked_booking(session, booking_id)
    row = session.get(BookingRequest, request_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise DeskError("This request could not be found.")
    if row.status != "pending":
        raise DeskError("This request has already been handled.")
    return row, booking


def approve_request(session, request_id, actor_id, comment=None, actor_role=None,
                    today=None, now=None):
    # Approval re-checks the dates, capacity, room state, permissions and price difference; a failure at any step rolls back the original booking.
    row, booking = locked_request(session, request_id)
    if booking.status in (CANCELLED, CHECKED_OUT):
        raise DeskError("The booking is no longer active.")
    target = row.target or {}
    if row.kind == "cancel":
        if booking.status != CONFIRMED or booking.checked_in_at is not None:
            raise DeskError("Only a confirmed, not yet checked-in booking can be cancelled.")
        # A request submitted after the deadline is a manager decision, not a desk one.
        submitted_local = (
            row.submitted_at.replace(tzinfo=timezone.utc)
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .replace(tzinfo=None)
            if row.submitted_at else None
        )
        if submitted_local and submitted_local > cancellation_deadline(booking):
            if actor_role != MANAGER:
                raise DeskError(
                    "This cancellation arrived after the deadline; only a manager can approve it."
                )
            exception_reason = (comment or "").strip()
            if not exception_reason:
                raise DeskError("A late cancellation needs the manager's reason in the decision note.")
            # A manager exception is a deliberate override, so both the manager's
            # reason and the guest's original reason are written to the audit trail.
            record_audit(session, actor_id, "late_cancellation_exception", "booking",
                         booking.id, reason=exception_reason,
                         details={"request_id": row.id,
                                  "guest_reason": row.reason,
                                  "submitted_at": submitted_local.isoformat()})
        refund = refundable_amount(session, booking.id)
        if refund > 0:
            session.add(PaymentRecord(
                booking_id=booking.id, kind="refund", amount=refund, actor_user_id=actor_id,
                result="success", reference=f"refund-{uuid4()}", request_id=row.id,
            ))
        session.execute(db.delete(RoomNight).where(RoomNight.booking_id == booking.id))
        booking.status = CANCELLED
        close_pending_requests(session, booking, actor_id, "Closed because the booking was cancelled.",
                               exclude_request_id=row.id)
        record_audit(session, actor_id, "cancel_by_request", "booking", booking.id,
                     reason=row.reason, details={"request_id": row.id,
                                                 "refund": format(refund, ".2f")})
    elif row.kind == "dates":
        try:
            new_in = date.fromisoformat(str(target.get("check_in")))
            new_out = date.fromisoformat(str(target.get("check_out")))
        except (TypeError, ValueError):
            raise DeskError("The requested dates are invalid.")
        stay = Stay(new_in, new_out, booking.guests)
        if stay.check_out <= stay.check_in:
            raise DeskError("The requested dates are invalid.")
        # Re-check the rules that applied when the guest submitted the request:
        # the request may have waited for days, or the arrival may now be today.
        now = now or hotel_now()
        submitted_local = (
            row.submitted_at.replace(tzinfo=timezone.utc)
            .astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
            if row.submitted_at else now
        )
        error = stay_error(stay, now, same_day_submitted_at=submitted_local)
        if error:
            raise DeskError(error)
        if booking.expected_arrival is not None:
            error = arrival_error(booking.expected_arrival, stay, now)
            if error:
                raise DeskError(error)
        new_deadline = deadline_for(new_in)
        if booking.cancel_by is None or new_deadline < booking.cancel_by:
            booking.cancel_by = new_deadline
        old_total = _rehouse(
            session, booking, stay, booking.room_type_id, today=today or now.date(),
        )
        _settle_price_difference(session, booking, old_total, actor_id, request_id=row.id)
        record_audit(session, actor_id, "apply_request", "booking", booking.id,
                     reason=row.reason, details={"request_id": row.id, "kind": "dates",
                                                 "check_in": stay.check_in.isoformat(),
                                                 "check_out": stay.check_out.isoformat(),
                                                 "cancel_by": booking.cancel_by.isoformat()})
    elif row.kind == "room_type":
        room_type_id = target.get("room_type_id")
        if not room_type_id or session.get(RoomType, room_type_id) is None:
            raise DeskError("The requested room type is unavailable.")
        stay = Stay(booking.check_in, booking.check_out, booking.guests)
        old_total = _rehouse(session, booking, stay, room_type_id, today=today)
        _settle_price_difference(session, booking, old_total, actor_id, request_id=row.id)
        record_audit(session, actor_id, "apply_request", "booking", booking.id,
                     reason=row.reason, details={"request_id": row.id, "kind": "room_type",
                                                 "room_type_id": room_type_id})
    elif row.kind == "extend":
        if booking.status not in (CONFIRMED, CHECKED_IN):
            raise DeskError("This booking can no longer be extended.")
        session.get(Customer, booking.customer_id, with_for_update={"read": True})
        if customer_is_blocked(session, booking.customer_id, utc_now()):
            raise DeskError(
                "This guest is blacklisted, so the extension cannot be approved. "
                "The booking is unchanged."
            )
        try:
            new_check_out = date.fromisoformat(str(target.get("check_out")))
        except (TypeError, ValueError):
            raise DeskError("The requested extension date is invalid.")
        if new_check_out <= booking.check_out:
            raise DeskError("The new check-out must be later than the current one.")
        added = Stay(booking.check_out, new_check_out, booking.guests)
        allocation_room_type(session, booking.room_type_id, booking.guests)
        session.get(Room, booking.room_id, with_for_update=True, populate_existing=True)
        room = session.scalar(
            select(Room.id).where(Room.id == booking.room_id, *free_room_conditions(added))
        )
        if room is None:
            raise DeskError("The room is not free for the added nights. The booking is unchanged.")
        rates = nightly_rates(session, booking.room_type, added)
        added_total = total_for_rates(rates)
        old_check_out = booking.check_out
        for rate in rates:
            day = rate.start
            while day < rate.end:
                add_night(session, booking, day, rate)
                day += timedelta(days=1)
        booking.check_out = new_check_out
        booking.total = booking.total + added_total
        # E07/C05: the added nights are collected when the extension is approved.
        session.add(PaymentRecord(
            booking_id=booking.id, kind="payment", amount=added_total,
            actor_user_id=actor_id, result="success", request_id=row.id,
            reference=f"pay-{uuid4()}",
        ))
        record_audit(session, actor_id, "apply_request", "booking", booking.id,
                     reason=row.reason, details={"request_id": row.id, "kind": "extend",
                                                 "old_check_out": old_check_out.isoformat(),
                                                 "new_check_out": new_check_out.isoformat(),
                                                 "added_total": format(added_total, ".2f"),
                                                 "payment": format(added_total, ".2f")})
    else:
        raise DeskError("This request type cannot be approved here.")
    row.status = "approved"
    row.handled_by = actor_id
    row.handled_at = utc_now()
    row.comment = comment
    return row


def reject_request(session, request_id, actor_id, comment=None):
    row, _ = locked_request(session, request_id)
    row.status = "rejected"
    row.handled_by = actor_id
    row.handled_at = utc_now()
    row.comment = comment
    record_audit(session, actor_id, "reject_request", "booking_request", row.id,
                 reason=comment or row.reason)
    return row


def find_customers(session, query, limit=8):
    """Look up a guest record by phone or name for a walk-in."""
    query = (query or "").strip()
    if not query:
        return []
    matching = Customer.name.icontains(query, autoescape=True)
    key = phone_key(query)
    if key:
        matching = matching | normalized_customer_phone().contains(key, autoescape=True)
    return session.scalars(
        select(Customer)
        .where(matching)
        .order_by(Customer.name, Customer.id)
        .limit(limit)
    ).all()


def phone_key(phone):
    # Ignore formatting, preserving the actual number and country prefix.
    return re.sub(r"[\s()-]+", "", phone or "").lower()


def normalized_customer_phone():
    return func.lower(func.regexp_replace(Customer.phone, "[[:space:]()-]", ""))


def new_walkin_customer(session, name, phone):
    # Uses a digest of the normalised phone number as the transaction mutex key; after waiting it re-checks for an existing customer, because the phone number itself is not globally unique.
    name, phone = (name or "").strip(), (phone or "").strip()
    if not name:
        raise DeskError("Enter the guest's name.")
    if not phone or not phone_key(phone):
        raise DeskError("Enter a contact phone for the walk-in.")
    if len(name) > 120 or len(phone) > 40:
        raise DeskError("The guest name or phone is too long.")
    # A transaction-scoped row lock serialises two new registrations using the
    # same phone, even when they are handled by different receptionists.
    # Customer.phone itself stays non-unique: shared numbers need staff selection.
    statement = mysql_insert(CustomerPhoneLock).values(
        lock_key=sha256(phone_key(phone).encode()).hexdigest(),
    )
    session.execute(statement.on_duplicate_key_update(lock_key=statement.inserted.lock_key))
    existing = session.scalar(select(Customer.id).where(
        normalized_customer_phone() == phone_key(phone),
    ).limit(1))
    if existing is not None:
        raise ExistingCustomerRequired(phone)
    customer = Customer(name=name, phone=phone)
    session.add(customer)
    session.flush()
    return customer


def create_walkin(session, actor_id, room_type_id, stay, *, customer_id=None,
                  name=None, phone=None, note=None, pay_now=True, room_id=None):
    # Prefer an explicitly selected customer, then check the blacklist; the new customer, booking, room nights and simulated payment must all succeed together.
    """Open a room for a guest at the desk: occupy the nights, take payment, check in.

    Reuses the same availability, capacity and price rules as the guest portal and
    refuses blacklisted guests, because the desk cannot bypass that check.
    """

    if customer_id:
        customer = session.get(Customer, customer_id, with_for_update={"read": True})
        if customer is None:
            raise DeskError("That guest record no longer exists.")
    else:
        customer = new_walkin_customer(session, name, phone)

    if customer_is_blocked(session, customer.id, utc_now()):
        raise DeskError("This guest is blacklisted; the desk cannot book or check them in.")

    now = hotel_now()
    room_type = allocation_room_type(session, room_type_id, stay.guests)
    if room_id is not None:
        room = session.get(Room, room_id)
        if room is None or room.room_type_id != room_type_id:
            raise DeskError("That room does not match the selected room type.")
        if room.housekeeping != "clean" and stay.check_in <= now.date():
            raise DeskError("That room is still marked dirty. Mark it cleaned first.")
    chosen_room = allocation.select_room(
        session, room_type_id, stay, now.date(), requested_room_id=room_id,
    )
    if chosen_room is None:
        raise DeskError("No room covers the whole stay. Nothing was booked.")
    rates = nightly_rates(session, room_type, stay)
    total = total_for_rates(rates)
    booking = Booking(
        customer_id=customer.id,
        room_id=chosen_room.id,
        room_type_id=room_type_id,
        actor_user_id=actor_id,
        idempotency_key=f"walkin-{uuid4()}",
        request_digest=f"walkin-{customer.id}-{stay.check_in}-{stay.check_out}",
        check_in=stay.check_in,
        check_out=stay.check_out,
        cancel_by=deadline_for(stay.check_in),
        guests=stay.guests,
        total=total,
        note=(note or "").strip() or None,
        status=CONFIRMED,
        expected_arrival=now.time().replace(second=0, microsecond=0),
    )
    session.add(booking)
    session.flush()
    day = stay.check_in
    while day < stay.check_out:
        rate = next(rate for rate in rates if rate.start <= day < rate.end)
        add_night(session, booking, day, rate)
        day += timedelta(days=1)
    allocation.record_assignment(chosen_room)

    if pay_now:
        session.add(PaymentRecord(
            booking_id=booking.id,
            kind="payment",
            amount=total,
            actor_user_id=actor_id,
            result="success",
            reference=f"pay-{uuid4()}",
            occurred_at=utc_now(),
        ))

    # A walk-in is standing at the desk, so the booking is checked in immediately.
    booking.status = CHECKED_IN
    booking.checked_in_at = utc_now()
    record_audit(session, actor_id, "create_booking", "booking", booking.id,
                 details={"source": "front_desk_walk_in", "customer": customer.name,
                          "payment": format(total, ".2f") if pay_now else None,
                          "checked_in": True})
    return booking


def contact_deadline(booking):
    """When the desk may start chasing a guest: the expected arrival, else end of day."""
    expected = booking.expected_arrival or time(23, 59)
    return datetime.combine(booking.check_in, expected)


def contact_customer(session, booking_id, actor_id, result, note=None, new_expected=None):
    """Record that the desk reached (or failed to reach) a guest about a late arrival."""
    booking = session.get(Booking, booking_id, options=(lazyload("*"),), with_for_update=True)
    if booking is None:
        raise DeskError("This booking could not be found.")
    if booking.status != CONFIRMED:
        raise DeskError("Only a booking that has not arrived can be chased.")
    result = (result or "").strip()
    if not result:
        raise DeskError("Record what happened when you contacted the guest.")
    if result == "reached_late" and new_expected is None:
        raise DeskError("A late-arrival contact needs the new expected arrival time.")
    booking.last_contact_at = utc_now()
    booking.last_contact_result = result[:40]
    if new_expected:
        booking.expected_arrival = new_expected
    record_audit(session, actor_id, "contact_customer", "booking", booking.id,
                 reason=(note or "").strip() or None,
                 details={"result": result,
                          "new_expected_arrival": new_expected.isoformat() if new_expected else None})
    return booking


def no_show_ready(booking, now):
    return booking.status == CONFIRMED and now.replace(tzinfo=None) > contact_deadline(booking)


def mark_no_show(session, booking_id, actor_id, reason, now):
    # Staff contact the guest and record the result first; only once the no-show is confirmed is the room released and the requests closed.
    """Release the room for a guest who confirmed they are not coming (or is unreachable)."""
    booking = session.get(Booking, booking_id, options=(lazyload("*"),), with_for_update=True)
    if booking is None:
        raise DeskError("This booking could not be found.")
    if booking.status != CONFIRMED or booking.checked_in_at is not None:
        raise DeskError("Only a booking that has not arrived can be marked as a no-show.")
    reason = (reason or "").strip()
    if not reason:
        raise DeskError("Give a reason before marking a no-show.")
    if booking.last_contact_at is None or not booking.last_contact_result:
        raise DeskError("Record a contact attempt before marking a no-show.")
    if not no_show_ready(booking, now):
        deadline = contact_deadline(booking)
        raise DeskError(
            "The expected arrival time has not passed yet "
            f"({deadline:%d %b %H:%M}). Contact the guest first or update the expected time."
        )
    refund = refundable_amount(session, booking.id)
    session.execute(db.delete(RoomNight).where(RoomNight.booking_id == booking.id))
    booking.status = NO_SHOW
    close_pending_requests(session, booking, actor_id, "Closed because the booking was marked no-show.")
    booking.no_show_at = utc_now()
    booking.no_show_reason = reason
    if refund > 0:
        # E08/AC16: a no-show returns the unrefunded balance in the same transaction.
        session.add(PaymentRecord(
            booking_id=booking.id, kind="refund", amount=refund,
            actor_user_id=actor_id, result="success", reference=f"refund-{uuid4()}",
        ))
    record_audit(session, actor_id, "mark_no_show", "booking", booking.id, reason=reason,
                 details={"room": booking.room.number,
                          "last_contact_result": booking.last_contact_result,
                          "refund": format(refund, ".2f")})
    return booking


def deadline_passed(booking, now):
    return now.replace(tzinfo=None) > cancellation_deadline(booking)
