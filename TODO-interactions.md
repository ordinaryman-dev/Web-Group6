# Hero Hotel Project Outstanding Interaction Checklist

> As of 2026-11-21 · mainline commit `fdbc1ce` · 105 MySQL integration tests passing
> Scope: F1–F8 / E01–E08 / C01–C07 / M01–M06
> Requirement change (confirmed with the user on 2026-11-21): the guest search selects dates only, with party size on the confirmation page; this is now the baseline and is no longer treated as an F1/C01 deviation.
> Note: only interactions that the user can click, submit and see feedback for are listed; pure backend refactoring is not included.

## 0. Status legend

| Marker | Meaning |
|---|---|
| ✅ | Done, backed by routes, templates or tests |
| 🟡 | Partially done; the main flow works but one interaction or consistency point is still missing |
| ❌ | Outstanding |
| ⛔ | Explicitly not planned; an O1–O6 optional item or a BR20 exclusion |

## 1. Completed capabilities (do not rebuild)

### Guest C01–C07

- ✅ Search and quote: 14-day stay window, same-day 22:00 cut-off, per-night prices, filter by bed type.
- ✅ Booking: writes the booking + per-night `RoomNight` + price lines inside a transaction; nothing is left behind on failure.
- ✅ My bookings: status tabs, booking details, 100-character note editing.
- ✅ Request flow: room-type change, date change, in-stay extension, cancellation request; requests never modify the original booking directly, and only one pending request per booking is allowed.
- ✅ Cancellation deadline: online submission before 18:00; after the deadline only a manager's exception cancellation is allowed.
- ✅ Account page: read-only personal details, password change, blacklist notice, cancellation/refund rule description.

### Front desk E01–E08

- ✅ E01 Room board: floors 1F–12F + Wing D, 293 rooms, floor tabs, 15-day timeline, global search (name/phone/room number/`BK-` booking reference).
- ✅ E01 Filters: room status, bed type, room type, window (with/without), whole-stay availability; non-matching items are greyed out but can still be opened in read-only detail.
- ✅ E01 Hover information: room number, room type, bed type, capacity, status, guest, booking, ETA/departure date, window.
- ✅ E02 Check-in: 6 pre-checks (confirmed, today, 14:00, no maintenance lock, cleaned, paid); the actual time is recorded.
- ✅ E02 Check-out: 12:00 late-checkout warning, early checkout releases unoccupied nights, overdue checkout warning; after checkout the room becomes "to clean".
- ✅ E03 Offline check-in: room type fixed by the current room, reuses capacity/price/blacklist rules, simulated payment and immediate check-in.
- ✅ E04 Blocking: set start/end dates and reason for vacant rooms; existing bookings are not overridden, each is listed with a same-room-type move offered.
- ✅ E05 Request approval: original booking vs. requested target comparison, approve/reject, rejection requires a reason.
- ✅ E06 Cancellation: on-time cancellation is approved directly; late cancellation is disabled for ordinary front desk, a supervisor can approve it and an audit entry is written.
- ✅ E07 Finance: simulated payment/refund, transaction history, refund cap = net payment, button loading state prevents double submission.
- ✅ E08 No-show: late arrival / no-show contact log; the UI requires a contact result to be recorded before marking no-show.
- ✅ Housekeeping: checkout auto-dirties, "mark as cleaned" in the drawer, dirty rooms are excluded from offline check-in and check-in checks.
- ✅ Overdue checkout protection: a room still `checked_in` after its departure date is never sold again.
- ✅ Fixed full-height sidebar: pinned on desktop with independent main-content scrolling; falls back to horizontal navigation on mobile.

### Management M01–M06

- ✅ Room types: create/edit, list/delist, bed type, capacity, base price.
- ✅ Rooms: create/edit, room type, operational start/end dates.
- ✅ Price rules: seasonal/date prices create, edit, deactivate; per-night price priority.
- ✅ Staff accounts: create, deactivate; historical bookings and audit retained.
- ✅ Manager's own password change.
- ✅ Blacklist: search customers by name/phone/email, add and remove restrictions; the blacklist blocks new bookings and offline check-in (for extension coverage see P1-10).
- ✅ Bookings: search by booking reference/name, status filter, details, payment/change history, supervisor exception cancellation.
- ✅ Reports and audit: occupancy report, CSV export, audit log search.

### Cross-module

- ✅ Role isolation: separate guest / staff / manager entry points and permission checks.
- ✅ Foundational concurrency/consistency tests for CSRF, transaction rollback, row locks, idempotency keys and unique constraints.
- ✅ Brand unified as Hero Hotel; migrations `20261113_06` and `20261113_07` applied.

---

## 2. Outstanding interactions

### Requirement gaps fixed on 2026-11-21 (C04/C05/C07/E05/E07/E08)

- ✅ **Cancellation deadline snapshot**: `bookings.cancel_by` is written at creation; reschedule approval takes the earlier of the "original deadline" and the "deadline for the new check-in date", and no longer drifts later with check_in. Migration `20261121_10` backfilled old data.
- ✅ **Reschedule keeps prices of unchanged nights**: `_reprice(keep_prices=True)` keeps the original `BookingPriceLine` amounts for overlapping calendar nights and applies current prices only to added/changed nights; a total price change automatically generates an adjustment payment/refund record (refund the excess, charge the shortfall).
- ✅ **Reschedule approval re-validation**: the dates branch of `approve_request` re-runs `stay_error` (14-day window, same-day 22:00) and `arrival_error` (expected arrival time), then goes through availability and the current quote.
- ✅ **Reschedule prefers the original room**: `allocation.select_room` prefers the original room when the room type is unchanged and the original room is available for the whole stay; load is compared only among the other rooms.
- ✅ **Server-side no-show rule**: a contact record is mandatory; marking automatically refunds all unrefunded amounts.
- ✅ **Extension additional payment**: extension approval writes a `PaymentRecord` in the same transaction that increases `booking.total`.
- ✅ **Late cancellation can still be submitted**: the guest side no longer hides or rejects late cancellations; the request enters the front-desk task queue and a supervisor approves it as an exception based on the submission time; the supervisor must enter an exception reason when approving.
- ✅ **Unpaid changes only adjust the amount due**: when a reschedule/room-type change raises the total but nothing has been paid, no payment record is generated; adjustments are made only when a payment exists. Extensions still record the additional payment separately per E07.
- ✅ **Task cards show the customer note**: the E05 approval card displays `Booking.note`.
- ✅ **Maintenance reassignment is forced to the same room type**: `desk.reassign` rejects changing the room type through reassignment (AC23).
- ✅ **Same-day reschedule judges 22:00 by submission time**: when approval runs after 22:00, the request submission time is used, so an on-time request is not wrongly treated as late.

### P0 · Core loop / data consistency (highest priority before the demo)

- [x] **P0-1 Server-side concurrent idempotency for payments/refunds** (fixed 2026-11-21)
  - User action: clicking "pay/refund" in two tabs at once, or double-clicking submit.
  - Fix: `record_payment` / `record_refund` first lock the Booking with `SELECT ... FOR UPDATE`, then read the balance; `payment_records` gains a unique constraint on `(actor_user_id, idempotency_key)`, the front-desk form carries a hidden idempotency key on every render, and duplicate submissions return the original record.
  - Acceptance: of two concurrent payment requests only one succeeds; `paid` never exceeds `total`; refunds never exceed net payments; covered by `tests/test_frontdesk_rules.py`.

- [x] **P0-2 E08 no-show enforces "contact trail" on the server** (fixed 2026-11-21)
  - User action: calling "mark no-show" without contacting the guest.
  - Fix: `mark_no_show` checks `last_contact_at` and `last_contact_result` and raises `DeskError` if either is missing; in the same transaction all unrefunded amounts are refunded and an audit entry is written.
  - Acceptance: no contact record → rejected; contact recorded and expected arrival time passed → room released and refunded; covered by tests.

- [x] **P0-3 Guest same-day room and housekeeping availability consistency** (verified implemented 2026-11-21)
  - `allocation.free_room_conditions` already appends `Room.housekeeping == "clean"` for `stay.check_in <= today`; guest search and booking both reuse this condition; `tests/test_regressions.py` covers "checkout dirties → not sellable → sellable after cleaning".

### P1 · Completeness and interaction consistency

- [x] **P1-1 E04 Pre-submit conflict pre-check after selecting block dates** (implemented)
  - `GET /frontdesk/blocks/preview` returns overlapping bookings; in the drawer `frontdesk.js` shows "N bookings conflict: BK-…" 150 ms after a date input changes, and the server still re-checks on save.

- [x] **P1-2 E05 Optimistic concurrency notice for cross-tab approval** (pre-click validation implemented)
  - Before submitting an approval/rejection, `frontdesk.js` fetches the notification feed once; if the request is no longer pending it blocks submission immediately, greys out the card and shows "Handled in another tab". Polling remains as a background fallback.

- [x] **P1-3 Manager blacklist removal switched to POST + CSRF** (reviewed, no issues)
  - GET on `remove_blacklist` only renders the confirmation form; `edit_form` is called only on `validate_on_submit()` (POST + CSRF), so the actual removal is not a GET side effect.

- [x] **P1-4 "Window" field added to the manager room form** (implemented)
  - `RoomForm.has_window` is a checkbox; `save_room` writes it and records it in the audit; `tests/test_manager.py` covers on/off.

- [x] **P1-5 Guest account detail editing (name/phone)** (implemented)
  - `/guest/account/profile` POST + the "Contact details" form on the account page; validates name/phone, writes an audit entry, and the front-desk booking drawer reads the same Customer.

- [x] **P1-6 Guest withdrawal of a pending request** (implemented)
  - `withdraw_guest_request` + the "Withdraw request" button on the details page; only the owner, only pending.

- [x] **P1-7 Staff account re-enable / password reset** (implemented)
  - The manager account page gains `Enable` and `Reset password`; the service layer `enable_staff` / `reset_staff_password` write audit entries; tests cover disabled login rejection, login after re-enabling and old password invalidation.

- [x] **P1-8 Regression tests for new front-desk features** (now 96 passed)
  - `tests/test_regressions.py` and `tests/test_frontdesk_rules.py` cover housekeeping, windows, refund cap, supervisor late cancellation, overdue occupancy, walk-in with a specified room, and the new C04/C05/C07/E07/E08 rules.

- [x] **P1-9 Manager booking search supports phone numbers** (implemented)
  - `manager.bookings` now uses `contains_any(query, Customer.name, Customer.phone, Room.number)`.

- [x] **P1-10 Blacklist blocks extension requests/approval** (implemented in code, dedicated regression test missing)
  - Both the extend branch of `create_guest_request` and the extend branch of `approve_request` call `customer_is_blocked`; a blacklist extension test is recommended.

### P2 · Experience and data completeness

- [ ] **P2-1 Floor physical layout / lift shafts / area fields**
  - Current: rule-based grid sorted by room number; no coordinates, lift shafts, area or orientation fields.
  - Where: add `rooms.area_sqm`, `rooms.position_x/y` or a floor-layout JSON; render the front-desk grid from the layout; make it editable in the manager UI.
  - Acceptance: floors 1F–12F can be arranged according to the real floor plan, with placeholders for lift shafts.

- [ ] **P2-2 Multi-night "timeline drag selection"**
  - Current: checkbox + check-out date for whole-stay filtering.
  - Where: support shift-click/drag start and end dates on the timeline, automatically writing `stay=1&check_out=...`.
  - Acceptance: after dragging 25–27, only rooms free for the whole period are highlighted.

- [ ] **P2-3 Out-of-service lock icon and richer hover information**
  - Current: red + "Out of service"; hover already shows room number/type/bed type/status/guest/booking/window.
  - Where: add a lock icon to blocked room cards; add area/orientation fields and include them in the hover panel.
  - Acceptance: blocked rooms are identifiable at a glance; hover information does not obstruct actions.

- [x] **P2-4 Booking list pagination/lazy loading** (implemented, 50 per page)
  - `_order_rows` returns `(rows, total)`, `?page=N` preserves tab/status/q; the template shows "X orders · page A of B" with Previous/Next.

- [ ] **P2-5 One-click demo data refresh**
  - Current: `seed-desk` is idempotent and skips when bookings already exist; local demo data ages with the calendar (301/304 expired not-arrived, 303 overdue not checked out).
  - Where: add `seed-demo-refresh` or `seed-desk --reset` that clears only demo bookings/occupancy/payments and leaves room types and rooms untouched.
  - Acceptance: one command before the demo generates arrival/in-house/due-out/late-arrival data for "today".

- [ ] **P2-6 Accessibility and keyboard operation** (partial)
  - Added: flash `aria-live`, booking rows with `tabindex`/Enter/Space to open, drawer auto-focus on the close button, Esc to close, aria-label on primary buttons.
  - Still to add: drawer focus trap, colour contrast audit, announcing filter result counts.

- [x] **P2-7 Notifications upgraded from static badge to live alerts** (polling implemented)
  - `frontdesk.js` fetches `/frontdesk/notifications.json` every 30 seconds (immediately when the page becomes visible again), synchronises the badge and counts, and greys out request cards already handled in other tabs.

- [x] **P2-8 Forgot password / email verification** (scoped out by course bounds)
  - No self-hosted email service (O3); forgotten passwords go through the manager `Reset password` action (P1-7).

---

## 3. Explicitly out of scope (O1–O6 / BR20)

| ID | Feature | Reason |
|---|---|---|
| ⛔ O1 | Multi-room group bookings | The current model is one booking per room; changing `RoomNight` and the allocation service exceeds the current Beta |
| ⛔ O2 | Promotional codes | Pricing already has base/seasonal/date tiers; another layer would squeeze validation time |
| ⛔ O3 | Email/SMS notifications | Requires an external service, outside the course scope; in-app badges replace notifications |
| ⛔ O4 | In-stay room moves within the system | Explicitly excluded by BR20; rooms can only be re-assigned after checkout |
| ⛔ O5 | Revenue metrics such as ADR / RevPAR | M06 only promises occupancy and CSV |
| ⛔ O6 | UI multi-language | Does not affect the business flow; the front desk is currently in English and reports are in Chinese |

---

## 4. Suggested development order

1. **P0-1 / P0-2 / P0-3**: first close the data-consistency and cross-channel availability gaps, so the demo does not show "can book but cannot check in / duplicate payment records".
2. **P1-1 / P1-2**: add block pre-checks and cross-tab approval notices; these are interactions explicitly required by the design.
3. **P1-8**: turn the new interactions into automated tests to prevent regressions.
4. **P1-3 ~ P1-7 / P1-9 / P1-10**: completeness of the manager, guest and blacklist areas.
5. **P2**: as remaining time allows, layout, drag-and-drop, pagination, accessibility and demo data refresh.

## 5. Manual acceptance checklist before the demo

- [ ] Guest searches for today's check-in → books → front desk takes payment after 14:00 → 6 checks pass → check-in → check-out → room becomes dirty → mark as cleaned → sellable again.
- [ ] Front desk clicks check-in before 14:00 → the button is disabled and the reason is shown.
- [ ] A maintenance block collides with an incoming booking → conflict is not overridden → same-room-type move → original price unchanged.
- [ ] Guest submits a reschedule/cancellation → front desk approves/rejects → the original booking changes only after approval.
- [ ] Late cancellation → disabled for ordinary front desk → supervisor approves with audit/refund.
- [ ] Late-arriving guest → record contact result → mark no-show → room released.
- [ ] Payment/refund: refunds never exceed net payments; submitting in two tabs at once produces no duplicate records (after P0-1).
- [ ] Window filter: on 3F selecting "No window" highlights only 306; selecting "With window" highlights the other 24 rooms.
- [ ] The sidebar stays pinned while scrolling; at 1280/1920 widths it does not overlap the main content.
