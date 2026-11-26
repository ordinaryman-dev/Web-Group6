# Standalone consistency entry point: no load, just run I1–I14 against the current database and print the results.
"""Run the post-condition SQL checks against the current database."""

from .lib import dbcheck


def main():
    checks = dbcheck.run_checks()
    width = max(len(check["title"]) for check in checks)
    print(f"{'ID':<4} {'Status':<6} {'Check':<{width}}  Actual")
    for check in checks:
        mark = "PASS" if check["passed"] else "FAIL"
        print(f"{check['id']:<4} {mark:<6} {check['title']:<{width}}  {check['actual']}")
    failed = [check for check in checks if not check["passed"]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
