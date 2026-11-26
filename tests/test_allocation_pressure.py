# Dual-mode allocation: verifies the 70% boundary, per-night pressure, real contiguous gaps, online/offline reuse and the policy change after locking.
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import allocation, booking, create_app, desk
from app.extensions import db
from app.models import Booking, Room, RoomBlock
from test_allocation import TODAY, inventory, reserve, seed_booking


DAY = timedelta(days=1)


@pytest.fixture
def four_rooms(app, inventory):
    with app.app_context():
        extra = Room(number=inventory["label"] + "-3", room_type_id=inventory["type"],
                     operational_from=date(2020, 1, 1))
        db.session.add(extra)
        db.session.commit()
        return {**inventory, "rooms": [*inventory["rooms"], extra.id]}


def fill_calendar(session, data, start):
    # The first two rooms keep a full seven-night and a full five-night gap; the other two are already sold out across the target period.
    first, second, *others = data["rooms"]
    seed_booking(session, data, first, start + 7*DAY, start + 14*DAY)
    seed_booking(session, data, second, start + 5*DAY, start + 14*DAY)
    for room_id in others:
        seed_booking(session, data, room_id, start, start + 14*DAY)


@pytest.mark.parametrize("threshold,dense", [("0.70", True), ("0.75", True), ("0.7501", False)])
def test_threshold_selects_five_night_gap_and_preserves_seven_night_booking(app, four_rooms, threshold, dense):
    data = four_rooms
    # The threshold takes effect at application start, so the test builds a new app rather than quietly changing global config during a request.
    configured = create_app({**app.config, "ALLOCATION_DENSE_THRESHOLD": threshold})
    with configured.app_context():
        fill_calendar(db.session, data, TODAY + DAY)
        db.session.commit()
        short = reserve(data, offset=1, nights=3)
        assert db.session.get(Booking, short.id).room_id == data["rooms"][int(dense)]
        if dense:
            long = reserve(data, offset=1, nights=7)
            assert db.session.get(Booking, long.id).room_id == data["rooms"][0]
        else:
            with pytest.raises(booking.BookingRejected) as refusal:
                reserve(data, offset=1, nights=7)
            assert refusal.value.code == "SOLD_OUT"


def test_pressure_uses_same_type_nightly_peak_incoming_room_and_ignores_old_order(app, inventory):
    data = inventory
    start = TODAY + DAY
    with app.app_context():
        rooms = [db.session.get(Room, room_id) for room_id in data["rooms"]]
        rooms += [Room(number=f"{data['label']}-{i+3}", room_type_id=data["type"],
                       operational_from=TODAY) for i in range(17)]
        db.session.add_all(rooms)
        db.session.flush()
        for i, room in enumerate(rooms[:13]):
            offset = 0 if i < 9 else (1 if i < 12 else 2)
            own = seed_booking(db.session, data, room.id, start + offset*DAY, start + 3*DAY)
        # An anomalous cancelled booking with leftover room-nights must not add to the effective booking pressure.
        seed_booking(db.session, data, rooms[-1].id, start, start + 3*DAY, status="cancelled")
        db.session.commit()
        stay = booking.Stay(start, start + 3*DAY, 1)
        # Including the new booking the three nights reach 50%, 65% and 70%, so the mode cannot be chosen from the three-night average.
        assert allocation.booking_pressure(db.session, data["type"], stay, TODAY) == Decimal("0.70")
        assert allocation.booking_pressure(db.session, data["type"], stay, TODAY,
                                           ignore_booking_id=own.id) == Decimal("0.65")


def test_pressure_deducts_operating_dates_and_deduplicates_maintenance(app, four_rooms):
    data = four_rooms
    first, second, third, fourth = data["rooms"]
    start = TODAY + DAY
    with app.app_context():
        db.session.get(Room, second).operational_from = start + DAY
        db.session.get(Room, third).operational_until = start + DAY
        for _ in range(2):
            db.session.add(RoomBlock(room_id=fourth, start_date=start, end_date=start + DAY, reason="Repair"))
        db.session.add(RoomBlock(room_id=second, start_date=start, end_date=start + 2*DAY,
                                 reason="Released repair", effective=False))
        seed_booking(db.session, data, first, start, start + 2*DAY)
        db.session.commit()
        # Only two rooms are on sale on the first night: one already taken plus this booking gives 100% pressure; overlapping maintenance counts only once.
        assert allocation.booking_pressure(db.session, data["type"],
                                           booking.Stay(start, start + 2*DAY, 1), TODAY) == Decimal("1")


def test_checked_in_guest_past_planned_departure_still_contributes_pressure(app, four_rooms):
    data = four_rooms
    with app.app_context():
        seed_booking(db.session, data, data["rooms"][0], TODAY - DAY, TODAY,
                     status="checked_in", arrived=datetime(2030, 6, 17, 7))
        db.session.commit()
        assert allocation.booking_pressure(db.session, data["type"],
                                           booking.Stay(TODAY + DAY, TODAY + 2*DAY, 1), TODAY) == Decimal("0.5")


def test_gap_can_end_at_maintenance_or_retirement_without_a_fourteen_day_cutoff(app, four_rooms):
    data = four_rooms
    first, second, *others = data["rooms"]
    with app.app_context():
        start = TODAY + 12*DAY
        db.session.get(Room, first).operational_until = start + 7*DAY
        db.session.add(RoomBlock(room_id=second, start_date=start + 5*DAY,
                                 end_date=start + 10*DAY, reason="Repair"))
        db.session.add(RoomBlock(room_id=second, start_date=start + 4*DAY,
                                 end_date=start + 5*DAY, reason="Cancelled", effective=False))
        for room_id in others:
            seed_booking(db.session, data, room_id, start, start + 10*DAY)
        db.session.commit()
        short = reserve(data, offset=12, nights=3)
        assert db.session.get(Booking, short.id).room_id == second
        long = reserve(data, offset=12, nights=7)
        assert db.session.get(Booking, long.id).room_id == first


def test_dense_ties_prefer_one_remaining_gap_to_two_short_pieces(app, four_rooms):
    data = four_rooms
    first, second, *others = data["rooms"]
    with app.app_context():
        # The requested stay covers nights 2–4. The first room has two free nights before it and the second has one either side: the total slack is equal.
        seed_booking(db.session, data, first, TODAY + 4*DAY, TODAY + 10*DAY)
        seed_booking(db.session, data, second, TODAY, TODAY + DAY)
        seed_booking(db.session, data, second, TODAY + 5*DAY, TODAY + 6*DAY)
        for room_id in others:
            seed_booking(db.session, data, room_id, TODAY + 2*DAY, TODAY + 10*DAY)
        db.session.commit()
        result = reserve(data, offset=2, nights=2)
        assert db.session.get(Booking, result.id).room_id == first


def test_bounded_gap_precedes_unbounded_gap_even_with_greater_load(app, four_rooms):
    data = four_rooms
    first, second, *others = data["rooms"]
    with app.app_context():
        seed_booking(db.session, data, second, TODAY + 6*DAY, TODAY + 10*DAY)
        for room_id in others:
            seed_booking(db.session, data, room_id, TODAY + DAY, TODAY + 10*DAY)
        db.session.commit()
        result = reserve(data, offset=1, nights=3)
        assert db.session.get(Booking, result.id).room_id == second
        assert db.session.get(Room, first).last_allocated_at is None


def test_equal_dense_gaps_keep_oldest_assignment_and_id_tiebreakers(app, four_rooms):
    data = four_rooms
    first, second, *others = data["rooms"]
    with app.app_context():
        for room_id in (first, second):
            seed_booking(db.session, data, room_id, TODAY + 8*DAY, TODAY + 15*DAY)
        for room_id in others:
            seed_booking(db.session, data, room_id, TODAY + DAY, TODAY + 10*DAY)
        db.session.get(Room, first).last_allocated_at = datetime(2020, 1, 1)
        db.session.get(Room, second).last_allocated_at = datetime(2019, 1, 1)
        db.session.commit()
        stay = booking.Stay(TODAY + DAY, TODAY + 4*DAY, 1)
        assert allocation.ranked_candidates(db.session, data["type"], stay, TODAY)[0].room_id == second
        db.session.get(Room, first).last_allocated_at = datetime(2019, 1, 1)
        db.session.commit()
        assert allocation.ranked_candidates(db.session, data["type"], stay, TODAY)[0].room_id == first


@pytest.mark.parametrize("preference", ["manual", "original"])
def test_dense_mode_keeps_manual_room_and_original_room_preferences(app, four_rooms, preference):
    data = four_rooms
    with app.app_context():
        start = TODAY + DAY
        fill_calendar(db.session, data, start)
        own = seed_booking(db.session, data, data["rooms"][0], start, start + 3*DAY)
        db.session.commit()
        options = {"requested_room_id" if preference == "manual" else "original_room_id": data["rooms"][0]}
        with Session(db.engine.execution_options(isolation_level="READ COMMITTED")) as session, session.begin():
            room = allocation.select_room(session, data["type"], booking.Stay(start, start + 3*DAY, 1),
                                          TODAY, ignore_booking_id=own.id, **options)
            assert room.id == data["rooms"][0]


def test_staff_walkin_uses_the_same_dense_mode(app, four_rooms):
    data = four_rooms
    with app.app_context():
        fill_calendar(db.session, data, TODAY)
        db.session.commit()
        with Session(db.engine.execution_options(isolation_level="READ COMMITTED")) as session, session.begin():
            row = desk.create_walkin(session, data["staff"], data["type"],
                                      booking.Stay(TODAY, TODAY + 3*DAY, 1), customer_id=data["customer"])
            assert row.room_id == data["rooms"][1]


def test_strategy_change_after_lock_rolls_back_and_retries_with_fresh_session(app, four_rooms, monkeypatch):
    data = four_rooms
    first, second, *others = data["rooms"]
    original_rank = allocation.ranked_candidates
    sessions = set()
    changed = False
    with app.app_context():
        start = TODAY + DAY
        seed_booking(db.session, data, first, start + 7*DAY, start + 14*DAY)
        seed_booking(db.session, data, second, start + 5*DAY, start + 14*DAY)
        for room_id in others:
            seed_booking(db.session, data, room_id, start + 14*DAY, start + 34*DAY)
        db.session.commit()

        def change_pressure(session, *args, **kwargs):
            nonlocal changed
            sessions.add(session)
            rows = original_rank(session, *args, **kwargs)
            if not changed:
                changed = True
                assert rows[0].room_id == first
                with Session(db.engine) as writer, writer.begin():
                    for room_id in others:
                        seed_booking(writer, data, room_id, start, start + 3*DAY)
            return rows

        monkeypatch.setattr(allocation, "ranked_candidates", change_pressure)
        result = reserve(data, offset=1, nights=3)
        assert db.session.get(Booking, result.id).room_id == second
        assert len(sessions) == 2
        assert db.session.get(Room, first).last_allocated_at is None


def test_two_concurrent_dense_allocations_do_not_share_a_room(app, four_rooms, monkeypatch):
    data = four_rooms
    with app.app_context():
        fill_calendar(db.session, data, TODAY + DAY)
        db.session.commit()
    gate = Barrier(2)
    calls = {}
    original_rank = allocation.ranked_candidates

    def synchronized_rank(session, *args, **kwargs):
        rows = original_rank(session, *args, **kwargs)
        calls[session] = calls.get(session, 0) + 1
        if calls[session] == 1 and len(calls) <= 2:
            assert rows[0].room_id == data["rooms"][1]
            gate.wait(timeout=10)
        return rows

    def book(_):
        with app.app_context():
            return reserve(data, offset=1, nights=3).id

    monkeypatch.setattr(allocation, "ranked_candidates", synchronized_rank)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(book, range(2)))
    with app.app_context():
        rooms = set(db.session.scalars(select(Booking.room_id).where(Booking.id.in_(results))))
        assert rooms == set(data["rooms"][:2])
        assert len(calls) == 3


@pytest.mark.parametrize("bad", ["70", "-0.1", "1.01", "NaN", "Infinity", "wrong", None])
def test_bad_threshold_is_rejected_at_startup(bad):
    with pytest.raises(ValueError, match="ALLOCATION_DENSE_THRESHOLD"):
        create_app({"ALLOCATION_DENSE_THRESHOLD": bad})


def test_threshold_environment_and_explicit_app_config(app, monkeypatch):
    monkeypatch.setenv("ALLOCATION_DENSE_THRESHOLD", "0.80")
    settings = {"SECRET_KEY": "threshold-test", "SQLALCHEMY_DATABASE_URI": app.config["SQLALCHEMY_DATABASE_URI"]}
    configured = create_app(settings)
    assert configured.config["ALLOCATION_DENSE_THRESHOLD"] == Decimal("0.80")
    with configured.app_context():
        engine = db.engine.execution_options(isolation_level="READ COMMITTED")
    # Outside the Flask context, a standalone Session still receives the same start-up configuration.
    with Session(engine) as session:
        assert session.get_bind().get_execution_options()["allocation_dense_threshold"] == Decimal("0.80")
    overridden = create_app({**settings, "ALLOCATION_DENSE_THRESHOLD": "0.75"})
    assert overridden.config["ALLOCATION_DENSE_THRESHOLD"] == Decimal("0.75")
