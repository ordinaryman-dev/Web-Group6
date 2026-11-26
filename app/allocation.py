# Shared automatic room allocation: spread load when pressure is low and prefer continuous gaps once the threshold is reached; re-checking after locking keeps concurrency safe.
"""Shared automatic room selection. The caller owns the transaction and retries."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import lazyload

from .models import Booking, Room, RoomBlock, RoomNight


HISTORY_DAYS = 30
DAY = timedelta(days=1)


class AllocationRetry(Exception):
    """The candidate changed while waiting. Roll back before selecting again."""


@dataclass(frozen=True)
class RoomCandidate:
    room_id: int
    past_nights: int
    future_nights: int
    last_allocated_at: datetime | None

    @property
    def load(self):
        return self.past_nights + self.future_nights


def free_room_conditions(stay, today, *, ignore_booking_id=None):
    # Exclude rooms that are occupied, blocked, out of service or overdue at check-out across the whole stay; same-day check-in also requires the room to be clean.
    booked = select(RoomNight.id).where(
        RoomNight.room_id == Room.id,
        RoomNight.stay_date >= stay.check_in,
        RoomNight.stay_date < stay.check_out,
    )
    overdue = select(Booking.id).where(
        Booking.room_id == Room.id, Booking.status == "checked_in",
        Booking.check_out < stay.check_in,
    )
    if ignore_booking_id is not None:
        booked = booked.where(RoomNight.booking_id != ignore_booking_id)
        overdue = overdue.where(Booking.id != ignore_booking_id)
    blocked = exists().where(
        RoomBlock.room_id == Room.id,
        RoomBlock.effective.is_(True),
        RoomBlock.start_date < stay.check_out,
        RoomBlock.end_date > stay.check_in,
    )
    conditions = [
        Room.operational_from <= stay.check_in,
        or_(Room.operational_until.is_(None), Room.operational_until >= stay.check_out),
        ~booked.exists(), ~blocked, ~overdue.exists(),
    ]
    if stay.check_in <= today:
        conditions.append(Room.housekeeping == "clean")
    return conditions


def room_inventory(session, room_type_id):
    # Read plain columns rather than cached ORM instances so the post-lock re-check sees the latest operational and housekeeping state.
    return {row.id: row for row in session.execute(select(
        Room.id, Room.operational_from, Room.operational_until, Room.housekeeping,
    ).where(Room.room_type_id == room_type_id))}


def booking_pressure(session, room_type_id, stay, today, *, ignore_booking_id=None, inventory=None):
    """Return the highest nightly projected usage ratio, including this booking."""
    # Pressure considers only this stay's room type and dates, not historical occupancy. When changing dates, exclude the original booking first and then add this room back.
    inventory = room_inventory(session, room_type_id) if inventory is None else inventory
    if not inventory:
        return Decimal("1")
    occupied = defaultdict(set)
    statement = select(RoomNight.room_id, RoomNight.stay_date).join(
        Booking, Booking.id == RoomNight.booking_id,
    ).where(
        RoomNight.room_id.in_(inventory),
        RoomNight.stay_date >= stay.check_in, RoomNight.stay_date < stay.check_out,
        Booking.status.in_(("confirmed", "checked_in")),
    )
    overdue = select(Booking.room_id).where(
        Booking.room_id.in_(inventory), Booking.status == "checked_in",
        Booking.check_out < stay.check_in,
    )
    if ignore_booking_id is not None:
        statement = statement.where(Booking.id != ignore_booking_id)
        overdue = overdue.where(Booking.id != ignore_booking_id)
    for room_id, night in session.execute(statement):
        occupied[night].add(room_id)
    # Stay consistent with the availability check: an overdue guest who has not checked out still occupies the room and must not be missed just because there are no future room nights.
    overdue_ids = set(session.scalars(overdue))
    blocks = session.execute(select(RoomBlock.room_id, RoomBlock.start_date, RoomBlock.end_date).where(
        RoomBlock.room_id.in_(inventory), RoomBlock.effective.is_(True),
        RoomBlock.start_date < stay.check_out, RoomBlock.end_date > stay.check_in,
    )).all()
    peak = Decimal("0")
    day = stay.check_in
    while day < stay.check_out:
        blocked_ids = {room_id for room_id, start, end in blocks if start <= day < end}
        capacity = sum(
            room.operational_from <= day
            and (room.operational_until is None or day < room.operational_until)
            and room.id not in blocked_ids
            and not (day <= today and room.housekeeping != "clean")
            for room in inventory.values()
        )
        if capacity == 0:
            return Decimal("1")
        # Existing overlapping bookings are still hotel commitments; when maintenance leaves too little capacity, pressure may exceed 100% and still follows the dense strategy.
        projected = Decimal(len(occupied[day] | overdue_ids) + 1) / capacity
        peak = max(peak, projected)
        day += DAY
    return peak


def gap_scores(session, room_ids, stay, today, inventory, *, ignore_booking_id=None):
    """Rank real continuous gaps: bounded first, least slack, then fewer pieces."""
    # Fetch the surrounding occupancy edges in one batch; scattered free nights must not be summed together, and day 14 is not treated as a real gap boundary.
    nights = select(
        RoomNight.room_id,
        func.max(case((RoomNight.stay_date < stay.check_in, RoomNight.stay_date))).label("previous"),
        func.min(case((RoomNight.stay_date >= stay.check_out, RoomNight.stay_date))).label("following"),
    ).where(RoomNight.room_id.in_(room_ids), RoomNight.stay_date >= today).group_by(RoomNight.room_id)
    if ignore_booking_id is not None:
        nights = nights.where(RoomNight.booking_id != ignore_booking_id)
    night_edges = {row.room_id: row for row in session.execute(nights)}
    block_edges = {row.room_id: row for row in session.execute(select(
        RoomBlock.room_id,
        func.max(case((RoomBlock.end_date <= stay.check_in, RoomBlock.end_date))).label("previous"),
        func.min(case((RoomBlock.start_date >= stay.check_out, RoomBlock.start_date))).label("following"),
    ).where(
        RoomBlock.room_id.in_(room_ids), RoomBlock.effective.is_(True), RoomBlock.end_date > today,
    ).group_by(RoomBlock.room_id))}
    scores = {}
    for room_id in room_ids:
        room = inventory[room_id]
        begins = max(today, room.operational_from)
        finishes = room.operational_until
        night = night_edges.get(room_id)
        block = block_edges.get(room_id)
        if night is not None and night.previous is not None:
            begins = max(begins, night.previous + DAY)
        if block is not None and block.previous is not None:
            begins = max(begins, block.previous)
        for edge in (night.following if night is not None else None,
                     block.following if block is not None else None):
            if edge is not None:
                finishes = min(finishes, edge) if finishes is not None else edge
        before = (stay.check_in - begins).days
        after = (finishes - stay.check_out).days if finishes is not None else None
        # A gap with no future end edge counts as open and ranks after bounded gaps; between open gaps, fewer leading empty nights are preferred.
        scores[room_id] = (
            after is None,
            before + (after if after is not None else 0),
            int(before > 0) + int(after is None or after > 0),
        )
    return scores


def ranked_candidates(session, room_type_id, stay, today, *, ignore_booking_id=None, exclude_room_ids=(), clean_only=False):
    # Load = nights actually stayed in the past 30 days + valid booked nights from today onwards; the two ranges do not overlap, and room ID provides the final stable ordering.
    """Count retained nights, excluding unfulfilled history and inactive bookings.

    Past nights use [today - 30, today) and actual Beijing check-in/out dates.
    Future nights use [today, infinity) for confirmed / checked-in orders.
    These disjoint ranges prevent counting a night twice.
    """
    arrived = func.date(func.convert_tz(Booking.checked_in_at, "+00:00", "+08:00"))
    departed = func.date(func.convert_tz(Booking.checked_out_at, "+00:00", "+08:00"))
    past = (
        (RoomNight.stay_date < today)
        & Booking.status.in_(("checked_in", "checked_out"))
        & Booking.checked_in_at.is_not(None)
        & (RoomNight.stay_date >= arrived)
        & or_(Booking.checked_out_at.is_(None), RoomNight.stay_date < departed)
    )
    future = (RoomNight.stay_date >= today) & Booking.status.in_(("confirmed", "checked_in"))
    workload = select(
        RoomNight.room_id,
        func.sum(case((past, 1), else_=0)).label("past"),
        func.sum(case((future, 1), else_=0)).label("future"),
    ).join(Booking, Booking.id == RoomNight.booking_id).join(Room, Room.id == RoomNight.room_id).where(
        Room.room_type_id == room_type_id,
        RoomNight.stay_date >= today - timedelta(days=HISTORY_DAYS),
        or_(past, future),
    )
    if ignore_booking_id is not None:
        workload = workload.where(Booking.id != ignore_booking_id)
    workload = workload.group_by(RoomNight.room_id).subquery()
    past_count = func.coalesce(workload.c.past, 0)
    future_count = func.coalesce(workload.c.future, 0)
    statement = select(Room.id, past_count, future_count, Room.last_allocated_at).outerjoin(
        workload, workload.c.room_id == Room.id,
    ).where(
        Room.room_type_id == room_type_id,
        *free_room_conditions(stay, today, ignore_booking_id=ignore_booking_id),
    )
    if exclude_room_ids:
        statement = statement.where(Room.id.not_in(exclude_room_ids))
    if clean_only:
        statement = statement.where(Room.housekeeping == "clean")
    rows = session.execute(statement.order_by(
        past_count + future_count,
        Room.last_allocated_at.is_not(None), Room.last_allocated_at, Room.id,
    )).all()
    candidates = [RoomCandidate(*row) for row in rows]
    if len(candidates) < 2:
        return candidates
    inventory = room_inventory(session, room_type_id)
    pressure = booking_pressure(
        session, room_type_id, stay, today, ignore_booking_id=ignore_booking_id, inventory=inventory,
    )
    # The Session may come from a web request, an approval thread or a script; the setting travels with the engine, so current_app is never read.
    threshold = session.get_bind().get_execution_options().get("allocation_dense_threshold", Decimal("0.70"))
    if pressure >= threshold:
        gaps = gap_scores(session, [row.room_id for row in candidates], stay, today, inventory,
                          ignore_booking_id=ignore_booking_id)
        # Existing load, never-allocated first, longest-idle and ID order act as the tie-breakers in dense mode.
        candidates.sort(key=lambda row: (
            *gaps[row.room_id], row.load, row.last_allocated_at is not None,
            row.last_allocated_at or datetime.min, row.room_id,
        ))
    return candidates


def select_room(session, room_type_id, stay, today, *, ignore_booking_id=None, exclude_room_ids=(),
                clean_only=False, original_room_id=None, requested_room_id=None):
    # Choose the candidate first, then let InnoDB take the row lock and re-check; if the candidate changed, raise so the caller rolls back and retries with a fresh Session.
    """Lock only the chosen target, plus an original room during reassignment.

    A stale or newly lower-ranked candidate aborts this whole attempt. The caller
    must retry with a fresh Session; it must not retain that lock and try another
    candidate. Two-room changes take Room locks in ascending primary-key order.
    """
    options = dict(
        ignore_booking_id=ignore_booking_id, exclude_room_ids=exclude_room_ids, clean_only=clean_only,
    )
    candidates = ranked_candidates(session, room_type_id, stay, today, **options)
    if requested_room_id is not None:
        candidates = [candidate for candidate in candidates if candidate.room_id == requested_room_id]
    if not candidates:
        return None
    # C07: when the room type did not change, the original room wins whenever it
    # still covers the whole stay. Load only decides between other rooms.
    prefer_original = original_room_id is not None and requested_room_id is None
    chosen = candidates[0].room_id
    if prefer_original:
        chosen = next(
            (candidate.room_id for candidate in candidates
             if candidate.room_id == original_room_id),
            chosen,
        )
    locks = {chosen}
    if original_room_id is not None:
        locks.add(original_room_id)
    for room_id in sorted(locks):
        session.get(Room, room_id, options=(lazyload("*"),),
                    with_for_update=True, populate_existing=True)
    current = ranked_candidates(session, room_type_id, stay, today, **options)
    if requested_room_id is not None:
        current = [candidate for candidate in current if candidate.room_id == requested_room_id]
    if not current:
        raise AllocationRetry()
    current_chosen = current[0].room_id
    if prefer_original:
        current_chosen = next(
            (candidate.room_id for candidate in current
             if candidate.room_id == original_room_id),
            current_chosen,
        )
    if current_chosen != chosen:
        raise AllocationRetry()
    return session.get(Room, chosen)


def record_assignment(room):
    # Microseconds distinguish successive successful assignments within one second.
    # This UPDATE is committed or rolled back with the booking and its RoomNight rows.
    # The rotation timestamp commits or rolls back with the booking, so a failed allocation never counts as successful usage.
    room.last_allocated_at = datetime.now(timezone.utc).replace(tzinfo=None)
