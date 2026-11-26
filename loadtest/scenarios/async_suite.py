# Async scenarios: driven by an aiohttp and asyncio event loop, covering room contention, peak-season allocation and stress load.
"""asyncio/aiohttp scenarios: contention, peak-season allocation and stress.

The tests are black-box HTTP tests.  Every virtual user logs in through the
real form, reads the confirmation page and posts the real booking form.  The
only difference from the thread-based suite is the client runtime: one event
loop releases all coroutines through :class:`asyncio.Barrier`.
"""

import asyncio
import random
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

from ..config import BASE_URL, day_range, in_days, iso
from ..lib import seed
from ..lib.async_http import AsyncGuestClient, async_public_client, new_session
from ..lib.metrics import Recorder


class AsyncFlowError(RuntimeError):
    """Async flow could not be prepared."""


async def _new_clients(accounts, base_url):
    sessions = [new_session() for _ in accounts]
    clients = [
        AsyncGuestClient(account["email"], account["password"], base_url, session)
        for account, session in zip(accounts, sessions)
    ]
    await asyncio.gather(*(client.login() for client in clients))
    return clients, sessions


async def _close(sessions):
    await asyncio.gather(*(session.close() for session in sessions), return_exceptions=True)


def _booking_row(booking_id):
    with seed.connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, room_id, room_type_id, check_in, check_out, status "
                "FROM bookings WHERE id = %s", (booking_id,),
            )
            return cursor.fetchone()


def _room_booking_counts(room_id, check_in, check_out):
    query = """
        SELECT COUNT(DISTINCT b.id) AS bookings,
               COUNT(rn.id) AS nights
        FROM bookings b
        LEFT JOIN room_nights rn
               ON rn.booking_id = b.id
              AND rn.stay_date >= %s AND rn.stay_date < %s
        WHERE b.room_id = %s AND b.status IN ('confirmed', 'checked_in')
          AND b.check_in < %s AND b.check_out > %s
    """
    with seed.connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, (check_in, check_out, room_id, check_out, check_in))
            return cursor.fetchone()


async def _fire_together(clients, fields_list, timeout=45):
    """Release every coroutine on an asyncio.Barrier, then collect results."""

    barrier = asyncio.Barrier(len(clients))

    async def attempt(index):
        try:
            async with asyncio.timeout(timeout):
                await barrier.wait()
        except (TimeoutError, asyncio.BrokenBarrierError):
            return {
                "status_code": 0, "latency_ms": 0.0, "outcome": "barrier_broken",
                "booking_id": None, "detail": "barrier timeout", "url": "",
            }
        try:
            return await clients[index].submit_booking(fields_list[index])
        except Exception as exc:  # noqa: BLE001 - keep client failures in the report
            return {
                "status_code": 0, "latency_ms": 0.0, "outcome": "http_error",
                "booking_id": None, "detail": f"{type(exc).__name__}: {exc}", "url": "",
            }

    return await asyncio.gather(*(attempt(index) for index in range(len(clients))))


async def run_conflict(users=20, rounds=3, base_url=BASE_URL, output_dir="loadtest/results",
                       label="async_conflict"):
    """Same-room contention over asyncio: N clients, exactly one booking."""

    seed.reset_load_bookings()
    fixture = seed.ensure_conflict_fixture()
    accounts = seed.ensure_guest_accounts(users)
    clients, sessions = await _new_clients(accounts, base_url)
    recorder = Recorder("async_conflict", users=users, label=label)
    recorder.start()
    round_rows = []
    try:
        for index in range(rounds):
            check_in, check_out = day_range(10 + index * 2, 2)
            prepared = await asyncio.gather(*(
                client.prepare_booking(
                    fixture["room_type_id"], iso(check_in), iso(check_out), guests=1
                )
                for client in clients
            ))
            fields = []
            failures = []
            for vu, (payload, elapsed, messages) in enumerate(prepared, start=1):
                recorder.record(
                    action="prepare", vu=vu, status_code=200 if payload else 0,
                    latency_ms=elapsed, outcome="ok" if payload else "prepare_failed",
                    detail="; ".join(message for _, message in messages)[:240],
                )
                if payload is None:
                    failures.append({"vu": vu, "messages": messages})
                else:
                    fields.append(payload)
            if failures:
                round_rows.append({
                    "round": index + 1, "kind": "async_book_20_clients", "aborted": True,
                    "prepared": len(fields), "prepare_failures": failures,
                    "check_in": iso(check_in), "check_out": iso(check_out),
                })
                continue
            results = await _fire_together(clients, fields)
            for result in results:
                recorder.record(
                    action="book", vu=0, status_code=result["status_code"],
                    latency_ms=result["latency_ms"], outcome=result["outcome"],
                    detail=result["detail"], extra={"booking_id": result["booking_id"]},
                )
            counts = Counter(result["outcome"] for result in results)
            db_counts = _room_booking_counts(
                fixture["room_id"], check_in, check_out
            )
            round_rows.append({
                "round": index + 1,
                "kind": "async_book_20_clients",
                "check_in": iso(check_in),
                "check_out": iso(check_out),
                "prepared": len(fields),
                "clients": len(clients),
                "outcomes": dict(counts),
                "successes": counts.get("success", 0),
                "only_one_booking": counts.get("success", 0) == 1,
                "distinct_booking_ids": sorted({
                    item["booking_id"] for item in results if item["booking_id"]
                }),
                "post_latency_ms": sorted(round(item["latency_ms"], 2) for item in results),
                "db": {
                    "bookings_for_round": int(db_counts["bookings"]),
                    "nights_for_round": int(db_counts["nights"]),
                    "expected_nights": 2,
                },
            })
    finally:
        await _close(sessions)
        recorder.stop()
    payload = {
        "fixture": fixture,
        "rounds": round_rows,
        "summary": recorder.summary(),
        "checks": {
            "exactly_one_per_round": all(
                row.get("successes") == 1 for row in round_rows
            ),
            "no_overbooking": all(
                row.get("db", {}).get("bookings_for_round") == 1 for row in round_rows
            ),
        },
    }
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    recorder.write(output_dir)
    (output / f"{label}.json").write_text(
        __import__("json").dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return payload


async def _single_assignment(code, room_prefix, base_url, expected_key,
                             output_dir, label, start_offset=20):
    fixture = seed.ensure_dense_fixture(code, room_prefix, start_offset=start_offset)
    accounts = seed.ensure_guest_accounts(1, prefix="vu")
    clients, sessions = await _new_clients(accounts, base_url)
    recorder = Recorder("async_dense", users=1, label=label)
    recorder.start()
    try:
        client = clients[0]
        fields, prepare_ms, messages = await client.prepare_booking(
            fixture["room_type_id"], fixture["check_in"], fixture["check_out"], guests=1
        )
        if fields is None:
            return {"fixture": fixture, "aborted": True,
                    "prepare_failures": messages, "summary": recorder.summary()}
        result = await client.submit_booking(fields)
        recorder.record("book", 1, result["status_code"], result["latency_ms"],
                        result["outcome"], detail=result["detail"],
                        extra={"booking_id": result["booking_id"]})
        row = _booking_row(result["booking_id"]) if result["booking_id"] else None
        expected = fixture[expected_key]
        passed = bool(row) and row["room_id"] == expected
        return {
            "fixture": fixture,
            "prepare_latency_ms": round(prepare_ms, 2),
            "result": result,
            "room": dict(row) if row else None,
            "expected_room": expected,
            "expected_key": expected_key,
            "passed": passed,
        }
    finally:
        await _close(sessions)
        recorder.stop()
        recorder.write(output_dir)


async def run_dense_assignment(mode="dense", base_url=BASE_URL, output_dir="loadtest/results"):
    """One booking under 83% pressure; dense picks least slack, balanced picks low load."""

    label = f"async_dense_{mode}"
    code = "lt-dense" if mode == "dense" else "lt-dense-b"
    prefix = "D" if mode == "dense" else "E"
    expected_key = "expected_dense_room" if mode == "dense" else "expected_balanced_room"
    # Guests may only book within the next 14 days, so the test stay must fall inside that window; the fixture occupancy around it can sit further out,
    # which also verifies that gap calculation is not truncated at day 14.
    payload = await _single_assignment(
        code, prefix, base_url, expected_key, output_dir, label,
        start_offset=8 if mode == "dense" else 9,
    )
    payload["mode"] = mode
    Path(output_dir, f"{label}.json").write_text(
        __import__("json").dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return payload


async def run_dense_concurrent(clients_count=12, base_url=BASE_URL,
                               output_dir="loadtest/results", label="async_dense_concurrent"):
    """Twelve clients, two free rooms: exactly two bookings, distinct rooms."""

    fixture = seed.ensure_dense_fixture("lt-dense-c", "F", start_offset=10)
    accounts = seed.ensure_guest_accounts(clients_count)
    clients, sessions = await _new_clients(accounts, base_url)
    recorder = Recorder("async_dense_concurrent", users=clients_count, label=label)
    recorder.start()
    try:
        prepared = await asyncio.gather(*(
            client.prepare_booking(
                fixture["room_type_id"], fixture["check_in"], fixture["check_out"], guests=1
            )
            for client in clients
        ))
        fields = [item[0] for item in prepared if item[0] is not None]
        if len(fields) != clients_count:
            return {"fixture": fixture, "aborted": True,
                    "prepared": len(fields)}
        results = await _fire_together(clients, fields)
        for result in results:
            recorder.record("book", 0, result["status_code"], result["latency_ms"],
                            result["outcome"], detail=result["detail"],
                            extra={"booking_id": result["booking_id"]})
        counts = Counter(result["outcome"] for result in results)
        rooms = set()
        booking_ids = sorted({
            result["booking_id"] for result in results if result["booking_id"]
        })
        for booking_id in booking_ids:
            row = _booking_row(booking_id)
            if row:
                rooms.add(row["room_id"])
        nights = 0
        if booking_ids:
            placeholders = ",".join(["%s"] * len(booking_ids))
            with seed.connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT COUNT(*) AS n FROM room_nights "
                        f"WHERE booking_id IN ({placeholders})",
                        tuple(booking_ids),
                    )
                    nights = int(cursor.fetchone()["n"])
        expected_rooms = {fixture["expected_dense_room"],
                          fixture["expected_balanced_room"]}
        return {
            "fixture": fixture,
            "clients": clients_count,
            "outcomes": dict(counts),
            "successes": counts.get("success", 0),
            "assigned_rooms": sorted(rooms),
            "expected_rooms": sorted(expected_rooms),
            "db_room_nights": nights,
            "expected_nights": 2 * fixture["nights"],
            "passed": (
                counts.get("success", 0) == 2
                and rooms == expected_rooms
                and nights == 2 * fixture["nights"]
            ),
            "result_rows": results,
        }
    finally:
        await _close(sessions)
        recorder.stop()
        recorder.write(output_dir)


def _stay(rng, first_offset=2, last_offset=12):
    check_in = in_days(rng.randint(first_offset, last_offset))
    nights = rng.choice([1, 1, 2, 2, 3])
    return check_in, check_in + timedelta(days=nights)


async def _run_async_workers(worker, users):
    start = asyncio.Event()
    ready = [0]
    gate = asyncio.Lock()

    async def wrapped(index):
        async with gate:
            ready[0] += 1
            if ready[0] == users:
                start.set()
        await start.wait()
        await worker(index + 1)

    await asyncio.gather(*(wrapped(index) for index in range(users)))


async def run_browse(users=20, duration=30, base_url=BASE_URL,
                     output_dir="loadtest/results", label=None):
    """Async S-browse: anonymous JSON and HTML search."""

    label = label or f"async_browse_{users}u"
    recorder = Recorder("async_browse", users=users, label=label)
    rng = random.Random(20261126 + users)

    async def worker(vu):
        # One connection pool per virtual user, so a shared client cannot mistake a client-side ceiling for server throughput.
        session = new_session()
        public = async_public_client(base_url, session)
        local_rng = random.Random(rng.random())
        deadline = time.time() + duration
        try:
            while time.time() < deadline:
                check_in, check_out = _stay(local_rng)
                started = time.perf_counter()
                if local_rng.random() < 0.7:
                    status = await public.search_api(iso(check_in), iso(check_out), guests=1)
                    action = "api_search"
                else:
                    status = await public.search_page(
                        iso(check_in), iso(check_out), guests=1,
                        bed_type=local_rng.choice(["all", "double", "king", "twin"]),
                    )
                    action = "search_page"
                recorder.record(action, vu, status, (time.perf_counter() - started) * 1000,
                                "ok" if status < 400 else ("http_error" if status >= 500 else "client_error"))
                await asyncio.sleep(0.05)
        finally:
            await session.close()

    recorder.start()
    try:
        await _run_async_workers(worker, users)
    finally:
        recorder.stop()
    recorder.write(output_dir)
    return recorder.summary()


async def _do_booking(recorder, client, vu, rng):
    check_in, check_out = _stay(rng)
    started = time.perf_counter()
    status, data = await client.search_api_data(
        iso(check_in), iso(check_out), guests=1
    )
    recorder.record("api_search", vu, status,
                    (time.perf_counter() - started) * 1000,
                    "ok" if status == 200 else "client_error")
    if status != 200 or not data:
        return False
    offers = [item for item in data.get("room_types", [])
              if item.get("available_count", 0) > 0]
    if not offers:
        return False
    offer = rng.choice(offers)
    started = time.perf_counter()
    fields, _, messages = await client.prepare_booking(
        offer["id"], iso(check_in), iso(check_out), guests=1
    )
    recorder.record("prepare", vu, 200 if fields else 0,
                    (time.perf_counter() - started) * 1000,
                    "ok" if fields else "unavailable",
                    detail="; ".join(message for _, message in messages)[:240])
    if fields is None:
        return False
    result = await client.submit_booking(fields)
    recorder.record("book", vu, result["status_code"], result["latency_ms"],
                    result["outcome"], detail=result["detail"],
                    extra={"booking_id": result["booking_id"]})
    return result["outcome"] == "success"


async def run_book(users=15, duration=30, base_url=BASE_URL,
                   output_dir="loadtest/results", label=None):
    """Async S-book: logged-in guests search and create real bookings."""

    label = label or f"async_book_{users}u"
    recorder = Recorder("async_book", users=users, label=label)
    rng = random.Random(20261127 + users)
    accounts = seed.ensure_guest_accounts(users)
    clients, sessions = await _new_clients(accounts, base_url)

    async def worker(vu):
        local_rng = random.Random(rng.random())
        deadline = time.time() + duration
        client = clients[vu - 1]
        while time.time() < deadline:
            try:
                await _do_booking(recorder, client, vu, local_rng)
            except Exception as exc:  # noqa: BLE001
                recorder.record("book", vu, 0, 0, "http_error",
                                detail=f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(local_rng.uniform(0.8, 1.6))

    recorder.start()
    try:
        await _run_async_workers(worker, users)
    finally:
        await _close(sessions)
        recorder.stop()
    recorder.write(output_dir)
    return recorder.summary()


async def run_mixed(users=20, duration=30, base_url=BASE_URL,
                    output_dir="loadtest/results", label=None):
    """Async S-mixed: search, booking and own-bookings traffic."""

    label = label or f"async_mixed_{users}u"
    recorder = Recorder("async_mixed", users=users, label=label)
    rng = random.Random(20261128 + users)
    accounts = seed.ensure_guest_accounts(users)
    clients, sessions = await _new_clients(accounts, base_url)
    anon_session = new_session()
    public = async_public_client(base_url, anon_session)

    async def worker(vu):
        local_rng = random.Random(rng.random())
        deadline = time.time() + duration
        client = clients[vu - 1]
        while time.time() < deadline:
            roll = local_rng.random()
            try:
                if roll < 0.55:
                    check_in, check_out = _stay(local_rng)
                    started = time.perf_counter()
                    status = await public.search_api(iso(check_in), iso(check_out), guests=1)
                    recorder.record("api_search", vu, status,
                                    (time.perf_counter() - started) * 1000,
                                    "ok" if status == 200 else "client_error")
                elif roll < 0.70:
                    check_in, check_out = _stay(local_rng)
                    started = time.perf_counter()
                    status = await public.search_page(iso(check_in), iso(check_out), guests=1)
                    recorder.record("search_page", vu, status,
                                    (time.perf_counter() - started) * 1000,
                                    "ok" if status == 200 else "client_error")
                elif roll < 0.95:
                    await _do_booking(recorder, client, vu, local_rng)
                else:
                    started = time.perf_counter()
                    status = await client.bookings_page()
                    recorder.record("bookings_page", vu, status,
                                    (time.perf_counter() - started) * 1000,
                                    "ok" if status == 200 else "client_error")
            except Exception as exc:  # noqa: BLE001
                recorder.record("mixed", vu, 0, 0, "http_error",
                                detail=f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(local_rng.uniform(0.2, 0.8))

    recorder.start()
    try:
        await _run_async_workers(worker, users)
    finally:
        await _close(sessions)
        await anon_session.close()
        recorder.stop()
    recorder.write(output_dir)
    return recorder.summary()
