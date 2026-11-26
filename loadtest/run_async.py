# Async entry point: asyncio and aiohttp drive the room race, peak-season allocation and stress scenarios, then raw samples are written.
"""Run the asyncio HTTP test suite.

    python -m loadtest.run_async --suite all
    python -m loadtest.run_async --suite dense --mode balanced --base-url http://127.0.0.1:5002
    python -m loadtest.run_async --suite stress --users 15 --duration 30
"""

import argparse
import asyncio
import json
from pathlib import Path

from .config import BASE_URL
from .lib import dbcheck, seed
from .scenarios import async_suite


def _print_conflict(payload):
    print("\n== Async same-room contention ==")
    for row in payload["rounds"]:
        if row.get("aborted"):
            print(f"  round {row['round']}: ABORTED {row.get('prepare_failures')}")
            continue
        print(
            f"  round {row['round']:>2} {row['check_in']}..{row['check_out']} "
            f"success={row['successes']} outcomes={row['outcomes']} "
            f"db_bookings={row['db']['bookings_for_round']} "
            f"db_nights={row['db']['nights_for_round']}"
        )
    print(f"  checks: {payload['checks']}")


def _print_dense(payload):
    print(f"\n== Async dense assignment ({payload.get('mode')}) ==")
    print(f"  fixture pressure={payload['fixture']['fixture_pressure']} "
          f"stay={payload['fixture']['check_in']}..{payload['fixture']['check_out']}")
    if payload.get("aborted"):
        print(f"  ABORTED {payload.get('prepare_failures')}")
        return
    row = payload.get("room") or {}
    print(f"  outcome={payload['result']['outcome']} booking_id={payload['result']['booking_id']} "
          f"room={row.get('room_id')} expected={payload['expected_room']} "
          f"passed={payload['passed']}")


def _print_summary(summary):
    print(f"\n== {summary['scenario']} · {summary['users']} users · "
          f"{summary['duration_s']}s ==")
    print(f"  requests={summary['requests']}  rps={summary['rps']}  "
          f"success_rate={summary['success_rate']:.1%}")
    print(f"  latency p50={summary['latency'].get('p50_ms')}ms  "
          f"p95={summary['latency'].get('p95_ms')}ms  "
          f"p99={summary['latency'].get('p99_ms')}ms  "
          f"max={summary['latency'].get('max_ms')}ms")
    print(f"  outcomes={summary['outcomes']}")


def main():
    parser = argparse.ArgumentParser(description="asyncio HTTP tests for Hero Hotel")
    parser.add_argument("--suite", choices=("all", "conflict", "dense", "dense-concurrent",
                                            "stress"), default="all")
    parser.add_argument("--mode", choices=("dense", "balanced"), default="dense",
                        help="single-assignment mode for --suite dense")
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--browse-users", type=int, default=None)
    parser.add_argument("--book-users", type=int, default=None)
    parser.add_argument("--mixed-users", type=int, default=None)
    parser.add_argument("--duration", type=int, default=30)
    parser.add_argument("--output", default="loadtest/results")
    args = parser.parse_args()

    seed.ensure_manager_account()
    before = dbcheck.server_counters()
    payload = {"suite": args.suite, "base_url": args.base_url}

    async def run():
        if args.suite in ("all", "conflict"):
            payload["conflict"] = await async_suite.run_conflict(
                users=args.users, rounds=3, base_url=args.base_url,
                output_dir=args.output, label="async_conflict",
            )
            _print_conflict(payload["conflict"])
        if args.suite in ("all", "dense"):
            payload["dense"] = await async_suite.run_dense_assignment(
                mode=args.mode, base_url=args.base_url, output_dir=args.output,
            )
            _print_dense(payload["dense"])
        if args.suite in ("all", "dense-concurrent"):
            payload["dense_concurrent"] = await async_suite.run_dense_concurrent(
                clients_count=args.users, base_url=args.base_url,
                output_dir=args.output, label="async_dense_concurrent",
            )
            item = payload["dense_concurrent"]
            print("\n== Async dense concurrent ==")
            print(f"  clients={item.get('clients')} successes={item.get('successes')} "
                  f"rooms={item.get('assigned_rooms')} expected={item.get('expected_rooms')} "
                  f"nights={item.get('db_room_nights')} passed={item.get('passed')}")
        if args.suite in ("all", "stress"):
            browse_users = args.browse_users or args.users
            book_users = args.book_users or args.users
            mixed_users = args.mixed_users or args.users
            payload["browse"] = await async_suite.run_browse(
                users=browse_users, duration=args.duration, base_url=args.base_url,
                output_dir=args.output, label=f"async_browse_{browse_users}u",
            )
            _print_summary(payload["browse"])
            payload["book"] = await async_suite.run_book(
                users=book_users, duration=args.duration, base_url=args.base_url,
                output_dir=args.output, label=f"async_book_{book_users}u",
            )
            _print_summary(payload["book"])
            payload["mixed"] = await async_suite.run_mixed(
                users=mixed_users, duration=args.duration, base_url=args.base_url,
                output_dir=args.output, label=f"async_mixed_{mixed_users}u",
            )
            _print_summary(payload["mixed"])

    asyncio.run(run())

    after = dbcheck.server_counters()
    checks = dbcheck.run_checks()
    payload["db_counters"] = {
        "before": before, "after": after,
        "delta": dbcheck.counter_delta(before, after),
    }
    payload["checks"] = checks
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "async_summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print("\n== Consistency checks ==")
    failed = 0
    for check in checks:
        mark = "PASS" if check["passed"] else "FAIL"
        failed += 0 if check["passed"] else 1
        print(f"  [{mark}] {check['id']} {check['title']}: {check['actual']}")
    print(f"\nResult: {len(checks) - failed}/{len(checks)} invariants passed; "
          f"wrote {output / 'async_summary.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
