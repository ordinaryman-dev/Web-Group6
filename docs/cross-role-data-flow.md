# Cross-role Data Flow (Guest / Front Desk / Management)

> Scope: this document describes only **data transfer between the three roles** — who writes, who reads, when it becomes visible, and what guarantees consistency.
> In-role UI (pagination, drag-and-drop, accessibility, staff account operations and so on) is out of scope.

## 1. The three roles and their entry points

| Role | Role name | Entry point | Main pages |
|---|---|---|---|
| Guest | `guest` | `/guest/` | Search, booking, my bookings, booking details, account |
| Front desk | `staff` | `/frontdesk` | Room-status grid, timeline, bookings, tasks, floor plan, action drawer |
| Management | `manager` | `/manage` | Room types, rooms, prices, staff, blacklist, bookings, reports, audit |

All three roles share the same MySQL database and the same set of business services (`app/booking.py`, `app/desk.py`, `app/manager_services.py`); there are no separate copies, so "transfer" is really **reading and writing the same rows**, with the emphasis on visibility timing and consistency.

## 2. Data flow list

| # | Data | Writer | Reader | Carrier | Visibility | Consistency |
|---|---|---|---|---|---|---|
| 1 | New booking | Guest booking `POST /guest/book` | Front-desk room board/bookings | `bookings`, `room_nights`, `booking_price_lines` | Next front-desk load / poll | Written in one transaction; failure rolls back the whole booking |
| 2 | Guest request (reschedule/room-type change/extension/cancellation) | Guest `POST /guest/bookings/<id>/requests/*` | Front-desk task queue | `booking_requests` (`status=pending`) | Within 30 seconds at the front desk (polling) or on refresh | Only one `pending` request per booking at a time |
| 3 | Request outcome | Front desk `POST /frontdesk/requests/<id>/approve|reject` | Guest booking details | `booking_requests.status` + `comment` | Next guest load / poll | Row lock + status check; repeat handling returns "already handled" |
| 4 | Request withdrawal | Guest `POST /guest/bookings/<id>/requests/<rid>/withdraw` | Front-desk queue | `booking_requests.status=withdrawn` | Within 30 seconds at the front desk | Only the owner, only a `pending` request |
| 5 | Payment / refund | Front desk `POST /frontdesk/bookings/<id>/pay|refund` | Guest booking details | `payment_records` | Next guest load | Refund cannot exceed net payments |
| 6 | Room reassignment | Front desk `POST /frontdesk/bookings/<id>/reassign` | Guest booking details | `bookings.room_id` | Next guest load | A room change does not change the price; an audit entry is written |
| 7 | Check-in / check-out | Front desk `POST .../check-in|check-out` | Guest booking details | `bookings.status`, `checked_in_at/out_at` | Next guest load | Six pre-check-in checks |
| 8 | Housekeeping status | Front desk check-out auto-dirties / `POST /frontdesk/rooms/<id>/clean` | Guest search | `rooms.housekeeping` | Next guest search | A dirty room is not sellable for same-day check-in |
| 9 | Price rules | Management `/manage/prices/*` | Guest search and quotes | `price_rules` | Next guest search | The single pricing entry point `quote()` for the whole group; booked prices are stored in `booking_price_lines` snapshots and do not follow later price changes |
| 10 | Room-type listing status | Management `/manage/room-types/<id>` | Guest search | `room_types.listed` | Next guest search | Delisting only affects new searches; existing bookings are unchanged |
| 11 | Blacklist | Management `/manage/blacklist` | Guest booking, front-desk offline check-in/extension | `blacklist_entries` | Immediately | Checked when booking, at offline check-in, and when submitting and approving an extension |
| 12 | Maintenance block | Front desk `POST /frontdesk/blocks` | Guest search, front-desk room board | `room_blocks` | Next guest search | A block does not override existing bookings; conflicts are flagged and a same-room-type move is offered |

## 3. Cross-role read endpoints (for polling)

| Endpoint | Role | Returns | Purpose |
|---|---|---|---|
| `GET /frontdesk/notifications.json` | Front desk | `counts` (pending review/overdue/conflicts/to clean), `items`, `pending[]`, `version` | Notification bell and task cards refresh every 30 seconds |
| `GET /guest/status.json` | Guest | `bookings{id:status}`, `requests{id:status}`, `version` | Guest pages refresh after discovering a front-desk outcome |

Both endpoints use a `version` string for change detection: the client acts only when the content has changed, avoiding pointless refreshes.

## 4. Known limitations

| Limitation | Description |
|---|---|
| Guests and management have **no** push | Only the always-open front-desk page polls; on the guest side only the booking details page polls, and other pages update on refresh |
| No version field on statuses | A `version` string is composed (booking status + request status); concurrent writes are protected by row locks and the state machine |
| O1–O6 not implemented | Group bookings, promotional codes, email/SMS, in-stay room moves, revenue metrics, multi-language |
| In-role UX not included | Booking pagination, timeline drag-and-drop, accessibility and similar are outside the cross-role scope |

## 5. How to verify

**Automated** (one test case spans all three roles):

```
tests/test_cross_end_flow.py
  guest booking → guest submits reschedule → request appears on the front-desk notification endpoint → same id appears on the front-desk task page
  → front desk rejects with a reason → guest status.json becomes rejected → guest details page shows the reason
  → front-desk queue no longer contains the request
tests/test_frontdesk_notifications.py    front-desk notification endpoint and page share one snapshot
tests/test_guest_request_withdraw.py     three-role visibility of withdrawal
tests/test_consistency_rules.py          dirty rooms do not appear in the guest's same-day search
```

Running:

```powershell
$env:TEST_DATABASE_URL='mysql+pymysql://hero:hero-test-pw@127.0.0.1:3307/empty_test_db?charset=utf8mb4'
.\.venv\Scripts\python.exe -m pytest -q
```

**Manual**:

1. The guest window submits a reschedule → within 30 seconds the front-desk bell increments by one and a card appears in Tasks
2. The front desk rejects with a reason → the guest window auto-refreshes within 30 seconds, the status becomes rejected and the reason is displayed
3. The front desk checks out and the room becomes dirty → the guest cannot find that room type when searching "today", but searching tomorrow works normally
4. Management blacklists a guest → the guest's extension submission is rejected; front-desk offline check-in is also rejected
5. Management changes a price → the guest sees the new price on a new search; already-booked prices are unchanged
