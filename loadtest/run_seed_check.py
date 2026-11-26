# F1 regression check: verify that after seed-demo → seed-rooms → seed-desk the demo bookings match real rooms, amounts and guest counts.
"""Check the demo seed data after the seed-desk fix.

Run this against a freshly seeded database:

    python -m loadtest.run_seed_check

It guards the F1 regression: no booking may point at a room type different from
its physical room, and no two room types may share a display name.
"""

import sys

from .lib import seed


CHECKS = [
    (
        "Total rooms = 293",
        "SELECT COUNT(*) AS n FROM rooms",
        293,
    ),
    (
        "Room types = 6 (no duplicate names)",
        "SELECT COUNT(*) AS n FROM room_types",
        6,
    ),
    (
        "Duplicate room-type name groups = 0",
        "SELECT COUNT(*) AS n FROM ("
        " SELECT name FROM room_types GROUP BY name HAVING COUNT(*) > 1"
        ") duplicates",
        0,
    ),
    (
        "Demo bookings = 7",
        "SELECT COUNT(*) AS n FROM bookings b JOIN users u ON u.id = b.actor_user_id "
        "WHERE u.email = 'desk@example.test'",
        7,
    ),
    (
        "Bookings with a mismatched room type = 0",
        "SELECT COUNT(*) AS n FROM bookings b JOIN rooms r ON r.id = b.room_id "
        "WHERE b.room_type_id <> r.room_type_id",
        0,
    ),
    (
        "Room-nights with a mismatched room type = 0",
        "SELECT COUNT(*) AS n FROM room_nights rn "
        "JOIN bookings b ON b.id = rn.booking_id "
        "JOIN rooms r ON r.id = rn.room_id "
        "WHERE b.room_type_id <> r.room_type_id",
        0,
    ),
    (
        "Bookings exceeding the room-type capacity = 0",
        "SELECT COUNT(*) AS n FROM bookings b JOIN room_types rt ON rt.id = b.room_type_id "
        "WHERE b.guests > rt.capacity",
        0,
    ),
    (
        "Demo totals differ from base price x nights = 0",
        "SELECT COUNT(*) AS n FROM bookings b "
        "JOIN room_types rt ON rt.id = b.room_type_id "
        "JOIN users u ON u.id = b.actor_user_id "
        "WHERE u.email = 'desk@example.test' "
        "AND b.total <> rt.base_price * DATEDIFF(b.check_out, b.check_in)",
        0,
    ),
    (
        "Per-night sum differs from booking total = 0",
        "SELECT COUNT(*) AS n FROM ("
        " SELECT b.id FROM bookings b JOIN booking_price_lines pl ON pl.booking_id = b.id"
        " GROUP BY b.id, b.total HAVING SUM(pl.amount) <> b.total"
        ") mismatched",
        0,
    ),
]


def main():
    failures = []
    with seed.connect() as connection:
        with connection.cursor() as cursor:
            print(f"{'Check':<48} {'Expected':>8} {'Actual':>8}  Result")
            for title, sql, expected in CHECKS:
                cursor.execute(sql)
                actual = int(cursor.fetchone()["n"])
                passed = actual == expected
                if not passed:
                    failures.append((title, expected, actual))
                print(f"{title:<48} {expected:>8} {actual:>8}  "
                      f"{'PASS' if passed else 'FAIL'}")
    print(f"\n{len(CHECKS) - len(failures)}/{len(CHECKS)} seed checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
