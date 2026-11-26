# Test data setup: create virtual users, the contention fixture room type and its single room, and clear bookings left by the previous run.
"""Database fixtures used only by the HTTP test harness."""

from datetime import date, timedelta

import pymysql
from werkzeug.security import generate_password_hash

from ..config import (
    CONFLICT_ROOM_NUMBER,
    CONFLICT_ROOM_TYPE_CODE,
    CONFLICT_ROOM_TYPE_NAME,
    GUEST_PASSWORD,
    MANAGER_EMAIL,
    MANAGER_PASSWORD,
    database_settings,
    hotel_today,
)
from ..lib.http import GuestClient


# Test accounts only exercise the login flow, so a low iteration count keeps load-test time from being spent on password hashing.
TEST_HASH_METHOD = "pbkdf2:sha256:1000"
LOAD_EMAIL_PATTERN = "%@load.test"


def connect():
    return pymysql.connect(
        **database_settings(),
        autocommit=False,
        cursorclass=pymysql.cursors.DictCursor,
    )


def ensure_guest_accounts(count, prefix="vu"):
    """Create (or reuse) ``count`` guest accounts and return their credentials."""

    accounts = []
    with connect() as connection:
        with connection.cursor() as cursor:
            for index in range(1, count + 1):
                email = f"{prefix}{index:03d}@load.test"
                cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
                row = cursor.fetchone()
                if row is None:
                    password_hash = generate_password_hash(
                        GUEST_PASSWORD, method=TEST_HASH_METHOD
                    )
                    cursor.execute(
                        "INSERT INTO users (email, password_hash, role, active) "
                        "VALUES (%s, %s, 'guest', 1)",
                        (email, password_hash),
                    )
                    user_id = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO customers (user_id, name, phone) VALUES (%s, %s, %s)",
                        (user_id, f"Load VU {index:03d}", f"139{index:08d}"),
                    )
                else:
                    user_id = row["id"]
                accounts.append({"email": email, "password": GUEST_PASSWORD, "user_id": user_id})
        connection.commit()
    return accounts


def ensure_manager_account():
    """Create a manager that the screenshot pass can use."""

    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM users WHERE email = %s", (MANAGER_EMAIL,))
            if cursor.fetchone() is None:
                cursor.execute(
                    "INSERT INTO users (email, password_hash, role, active) "
                    "VALUES (%s, %s, 'manager', 1)",
                    (
                        MANAGER_EMAIL,
                        generate_password_hash(MANAGER_PASSWORD, method=TEST_HASH_METHOD),
                    ),
                )
        connection.commit()
    return {"email": MANAGER_EMAIL, "password": MANAGER_PASSWORD}


def ensure_conflict_fixture():
    """Return the dedicated room type/room used by the same-room contention test."""

    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM room_types WHERE code = %s", (CONFLICT_ROOM_TYPE_CODE,)
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "INSERT INTO room_types "
                    "(code, name, description, capacity, base_price, listed, bed_type) "
                    "VALUES (%s, %s, %s, 1, 300.00, 1, 'single')",
                    (CONFLICT_ROOM_TYPE_CODE, CONFLICT_ROOM_TYPE_NAME,
                     "One-room inventory for HTTP contention tests."),
                )
                room_type_id = cursor.lastrowid
            else:
                room_type_id = row["id"]
            cursor.execute(
                "SELECT id FROM rooms WHERE number = %s", (CONFLICT_ROOM_NUMBER,)
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "INSERT INTO rooms "
                    "(number, room_type_id, operational_from, housekeeping, has_window) "
                    "VALUES (%s, %s, %s, 'clean', 1)",
                    (CONFLICT_ROOM_NUMBER, room_type_id, date(2020, 1, 1)),
                )
                room_id = cursor.lastrowid
            else:
                room_id = row["id"]
                cursor.execute(
                    "UPDATE rooms SET room_type_id = %s, housekeeping = 'clean', "
                    "operational_until = NULL, last_allocated_at = NULL WHERE id = %s",
                    (room_type_id, room_id),
                )
        connection.commit()
    return {"room_type_id": room_type_id, "room_id": room_id,
            "room_number": CONFLICT_ROOM_NUMBER}


def _delete_bookings(cursor, where_sql, params):
    """Delete every row that hangs off matching bookings, children first."""

    booking_filter = (
        f"JOIN bookings b ON {{table}}.booking_id = b.id {where_sql}"
    )
    for table in ("payment_records", "booking_requests", "booking_price_lines", "room_nights"):
        cursor.execute(
            f"DELETE {table} FROM {table} {booking_filter.format(table=table)}",
            params,
        )
    cursor.execute(f"DELETE b FROM bookings b {where_sql}", params)


def reset_load_bookings():
    """Remove bookings created by previous load runs so a re-run starts clean."""

    with connect() as connection:
        with connection.cursor() as cursor:
            _delete_bookings(
                cursor,
                "JOIN users u ON b.actor_user_id = u.id WHERE u.email LIKE %s",
                (LOAD_EMAIL_PATTERN,),
            )
            cursor.execute(
                "SELECT id FROM room_types WHERE code = %s", (CONFLICT_ROOM_TYPE_CODE,)
            )
            row = cursor.fetchone()
            if row:
                _delete_bookings(
                    cursor,
                    "WHERE b.room_type_id = %s",
                    (row["id"],),
                )
                cursor.execute(
                    "DELETE FROM room_blocks WHERE room_id = "
                    "(SELECT id FROM rooms WHERE number = %s)",
                    (CONFLICT_ROOM_NUMBER,),
                )
                cursor.execute(
                    "UPDATE rooms SET housekeeping = 'clean', operational_until = NULL, "
                    "last_allocated_at = NULL WHERE number = %s",
                    (CONFLICT_ROOM_NUMBER,),
                )
        connection.commit()


def remove_conflict_fixture():
    """Drop the one-room fixture after the contention suite, so demo screenshots stay at 293 rooms."""

    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM room_types WHERE code = %s", (CONFLICT_ROOM_TYPE_CODE,)
            )
            row = cursor.fetchone()
            if not row:
                return
            room_type_id = row["id"]
            _delete_bookings(cursor, "WHERE b.room_type_id = %s", (room_type_id,))
            cursor.execute("DELETE FROM room_blocks WHERE room_id IN "
                           "(SELECT id FROM rooms WHERE room_type_id = %s)", (room_type_id,))
            cursor.execute("DELETE FROM rooms WHERE room_type_id = %s", (room_type_id,))
            cursor.execute("DELETE FROM room_types WHERE id = %s", (room_type_id,))
        connection.commit()


def _insert_fixture_booking(cursor, *, customer_id, actor_user_id, room_type_id, room_id,
                            check_in, check_out, price, label):
    """Insert one confirmed fixture booking with its nights and price lines."""

    nights = (check_out - check_in).days
    cursor.execute(
        "INSERT INTO bookings (customer_id, room_id, room_type_id, actor_user_id, "
        "idempotency_key, request_digest, check_in, check_out, guests, status, total, note) "
        "VALUES (%s, %s, %s, %s, %s, 'dense-fixture', %s, %s, 1, 'confirmed', %s, %s)",
        (customer_id, room_id, room_type_id, actor_user_id, f"dense-fixture-{label}",
         check_in, check_out, price * nights, "peak-season fixture"),
    )
    booking_id = cursor.lastrowid
    for day in range(nights):
        night = check_in + timedelta(days=day)
        cursor.execute(
            "INSERT INTO room_nights (room_id, stay_date, booking_id) VALUES (%s, %s, %s)",
            (room_id, night, booking_id),
        )
        cursor.execute(
            "INSERT INTO booking_price_lines (booking_id, stay_date, amount) "
            "VALUES (%s, %s, %s)",
            (booking_id, night, price),
        )
    return booking_id


def ensure_dense_fixture(code, room_prefix, start_offset=20, nights=3, rooms=6):
    """Build a high-pressure fixture with two free rooms that have different gaps.

    Four of six rooms are occupied on the target night, so projected pressure is
    ``(4 + 1) / 6 = 83.3%`` and the dense strategy applies.  The two free rooms
    have the same room type but different continuous gaps:

    * ``<prefix>905`` - occupied six nights before, one night after: slack 1,
      load 7.
    * ``<prefix>906`` - one night before, one night after: slack 5, load 2.

    Dense allocation should pick 905 (least slack); balanced allocation (a
    threshold above 83.3%) should pick 906 (lower load).  The fixture is
    idempotent: previous bookings for this room type are removed first.
    """

    start = hotel_today() + timedelta(days=start_offset)
    end = start + timedelta(days=nights)
    account = ensure_guest_accounts(1, prefix="vu")[0]
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM customers WHERE user_id = %s",
                           (account["user_id"],))
            customer_id = cursor.fetchone()["id"]
            cursor.execute("SELECT id FROM room_types WHERE code = %s", (code,))
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "INSERT INTO room_types "
                    "(code, name, description, capacity, base_price, listed, bed_type) "
                    "VALUES (%s, %s, %s, 2, 300.00, 1, 'double')",
                    (code, f"Load Test Dense {room_prefix}", "Peak-season allocation fixture."),
                )
                room_type_id = cursor.lastrowid
            else:
                room_type_id = row["id"]
            room_ids = []
            for index in range(rooms):
                number = f"{room_prefix}{901 + index}"
                cursor.execute("SELECT id FROM rooms WHERE number = %s", (number,))
                row = cursor.fetchone()
                if row is None:
                    cursor.execute(
                        "INSERT INTO rooms (number, room_type_id, operational_from, "
                        "housekeeping, has_window) VALUES (%s, %s, %s, 'clean', 1)",
                        (number, room_type_id, date(2020, 1, 1)),
                    )
                    room_ids.append(cursor.lastrowid)
                else:
                    room_ids.append(row["id"])
                    cursor.execute(
                        "UPDATE rooms SET room_type_id = %s, housekeeping = 'clean', "
                        "operational_until = NULL, last_allocated_at = NULL WHERE id = %s",
                        (room_type_id, row["id"]),
                    )
            _delete_bookings(cursor, "WHERE b.room_type_id = %s", (room_type_id,))
            for room_id in room_ids[:4]:
                _insert_fixture_booking(
                    cursor, customer_id=customer_id, actor_user_id=account["user_id"],
                    room_type_id=room_type_id, room_id=room_id,
                    check_in=start, check_out=start + timedelta(days=1),
                    price=300, label=f"night1-{room_id}",
                )
            _insert_fixture_booking(
                cursor, customer_id=customer_id, actor_user_id=account["user_id"],
                room_type_id=room_type_id, room_id=room_ids[4],
                check_in=start - timedelta(days=6), check_out=start,
                price=300, label=f"before-long-{room_ids[4]}",
            )
            _insert_fixture_booking(
                cursor, customer_id=customer_id, actor_user_id=account["user_id"],
                room_type_id=room_type_id, room_id=room_ids[4],
                check_in=end + timedelta(days=1), check_out=end + timedelta(days=2),
                price=300, label=f"after-one-{room_ids[4]}",
            )
            _insert_fixture_booking(
                cursor, customer_id=customer_id, actor_user_id=account["user_id"],
                room_type_id=room_type_id, room_id=room_ids[5],
                check_in=start - timedelta(days=2), check_out=start - timedelta(days=1),
                price=300, label=f"before-one-{room_ids[5]}",
            )
            _insert_fixture_booking(
                cursor, customer_id=customer_id, actor_user_id=account["user_id"],
                room_type_id=room_type_id, room_id=room_ids[5],
                check_in=end + timedelta(days=7), check_out=end + timedelta(days=8),
                price=300, label=f"after-four-{room_ids[5]}",
            )
        connection.commit()
    return {
        "code": code,
        "room_type_id": room_type_id,
        "rooms": room_ids,
        "numbers": [f"{room_prefix}{901 + index}" for index in range(rooms)],
        "check_in": start.isoformat(),
        "check_out": end.isoformat(),
        "nights": nights,
        "expected_dense_room": room_ids[4],
        "expected_balanced_room": room_ids[5],
        "fixture_pressure": "5/6",
    }


def remove_dense_fixture(code):
    """Remove a dense fixture's bookings and rooms after the suite."""

    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM room_types WHERE code = %s", (code,))
            row = cursor.fetchone()
            if not row:
                return
            room_type_id = row["id"]
            _delete_bookings(cursor, "WHERE b.room_type_id = %s", (room_type_id,))
            cursor.execute("DELETE FROM room_blocks WHERE room_id IN "
                           "(SELECT id FROM rooms WHERE room_type_id = %s)", (room_type_id,))
            cursor.execute("DELETE FROM rooms WHERE room_type_id = %s", (room_type_id,))
            cursor.execute("DELETE FROM room_types WHERE id = %s", (room_type_id,))
        connection.commit()


def login_clients(count, base_url, prefix="vu"):
    """Create the accounts and return logged-in :class:`GuestClient` objects."""

    accounts = ensure_guest_accounts(count, prefix=prefix)
    clients = [
        GuestClient(account["email"], account["password"], base_url)
        for account in accounts
    ]
    for client in clients:
        client.login()
    return clients
