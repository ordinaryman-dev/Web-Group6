# Hero Hotel Test Report — 2026-11-26

Peak-season allocation, concurrency, stress and asynchronous-client test report for
`main @ 3d98ba5` (dual-mode room allocation with the 70% pressure switch).

## Files

| File | Description |
| --- | --- |
| `Test-Report-2026-11-26.pdf` | Final report, 27 pages, with cover, contents, 13 charts and 6 screenshots |
| `Test-Report-2026-11-26.docx` | Editable version; the contents page is a Word field and can be refreshed |
| `Test-Report-2026-11-26.html` | Source HTML consumed by `loadtest/tools/html_to_docx.py` |
| `assets/charts/` | 13 charts generated from the raw load-test JSON by `loadtest/tools/make_charts.py` |
| `assets/screenshots/` | 6 browser screenshots; the 2026-11-24 commit changes allocation only, so the UI is unchanged from 2026-11-21 |

## Headline results

- 153 MySQL integration tests passed (23 new cases for the dual-mode allocation).
- 7/7 threaded and 3/3 asyncio contention rounds produced exactly one booking.
- At 83.3% pressure the 70% threshold picked the least-slack room (299); the same
  fixture with a 100% threshold picked the low-load room (306).
- 20 clients competing for two free rooms produced exactly two bookings and six nights.
- 15/15 consistency invariants and 9/9 seed checks passed; no 5xx responses.
- Design load: browse 20 VU 105.2 req/s, book 15 VU 29.3 req/s, mixed 15 VU 34.7 req/s,
  all with P95 below 1 s.
- A/B against `67a2ee7`: mixed 20 VU drops from 45.5 to 27.5 req/s and P95 rises from
  300 ms to 1,061 ms because the ranking runs twice and the second run holds the room
  lock. Mixed design load is therefore 15 VU until that is optimised.

## Test code

- `loadtest/run_conflict.py` — same-room contention, idempotency, false sold-out probe
- `loadtest/run_stress.py` / `run_ramp.py` — S-browse, S-book, S-mixed and ramps
- `loadtest/run_async.py` — asyncio contention, dense allocation and stress (`--suite dense`)
- `loadtest/lib/async_http.py`, `loadtest/scenarios/async_suite.py` — aiohttp client and scenarios
- `loadtest/run_seed_check.py` — 9 seed-data checks guarding the F1 fix
- `loadtest/run_dbcheck.py` — I1–I15 consistency SQL
- `loadtest/results/` — raw CSV/JSON, pytest baseline, A/B baseline and final checks

## Regeneration

```powershell
# 1) English charts
python loadtest/tools/make_charts.py --lang en --results loadtest/results `
  --output "<this directory>/assets/charts"

# 2) DOCX and PDF
python loadtest/tools/html_to_docx.py --html "<this directory>/Test-Report-2026-11-26.html" `
  --font "Segoe UI" --lang en --output "<this directory>/Test-Report-2026-11-26.docx"
```

The layout script reads the semantic structure of the HTML only; narrative, table values
and figure captions come from that file. Re-run the commands after editing the HTML.
