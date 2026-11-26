# Code Structure and Comment Guide

The project continues to use Flask, Jinja, vanilla JavaScript, CSS and MySQL, with no new front-end framework introduced. Comments explain what each part does and why key rules are handled the way they are; page labels, API fields and database identifiers remain in English.

## Suggested reading order

1. `app/__init__.py`: creates the application and registers routes; `app/extensions.py`: provides the database, login and CSRF utilities.
2. `app/models.py`: the relationships between accounts, customers, room types, physical rooms, bookings, room nights, price snapshots, payments and audit records.
3. `app/auth.py`: shared login, registration and role entry points.
4. `app/guest.py`: guest pages; `app/frontdesk.py`: staff operation entry point; `app/manager.py`: manager operation entry point.
5. `app/booking.py`, `app/desk.py`, `app/manager_services.py`: the business services that actually check rules and write to the database.
6. `app/allocation.py`, `app/pricing.py`, `app/reports.py`: the room allocation, pricing and reporting logic shared by all three entry points.

## How the staff workbench is divided

`frontdesk.py` only receives requests, validates forms, calls services and returns results. `frontdesk_forms.py` centralises the form fields; `account_forms.py` provides the password-change validation shared by all three roles.

`frontdesk_views.py` only prepares page data, assembled in the following order:

- `_selection_context`: handles the date, floor, search and filter parameters.
- `_board_context`: organises the room-status board, floor plan and timeline.
- `_shift_context`: organises shift figures, notifications and overdue arrival items.
- `_drawer_context`: decides which actions and descriptions are visible for the selected booking or room.
- `_form_context`: prepares forms with their own prefixes.
- `_list_context`: calculates pagination for the booking and task lists.

`templates/frontdesk/index.html` keeps the page skeleton, while the sidebar, top bar, room-status board, bookings, tasks and the two types of drawer are placed in separate `_*.html` partials. The partials share the same context, and form action URLs and field names stay consistent.

## Following a single booking end to end

After a guest selects a room type and submits, `guest.py` validates the input, `booking.py` checks the customer, dates, idempotency key and quote, and `allocation.py` selects one physical room available for the whole stay. On success the booking, per-night occupancy, per-night price snapshots and audit entries are committed together; if any step fails, everything rolls back together. Staff and managers then read the same records.

Allocation first evaluates the peak booking pressure for the same room type, counting every night of this stay in the new booking. Below the default 70% it selects by load and rotation; at 70% it first matches the tightest contiguous gap, then compares load and rotation. Allocation load is still "room nights actually occupied in the last 30 days plus valid booked room nights from today onwards". Detailed rules for threshold configuration, open gaps and concurrency re-checks are in [Room allocation strategy and thresholds](allocation-strategy.md). The placement of rooms in the room-status diagram is unrelated to the actual allocation algorithm.

## Boundaries to preserve during refactoring

- Database locks are enforced by MySQL/InnoDB; Python is responsible for acquiring locks inside the transaction and re-checking state.
- The `(room_id, stay_date)` unique constraint must be preserved; do not rely on disabled buttons in the page alone.
- The transaction block is the commit boundary; on failure an exception is raised to exit and the outer layer converts it into a response. Competition errors such as deadlocks and lock timeouts are retried a limited number of times with a new Session.
- Quotes use the shared pricing service; existing bookings use their saved price snapshots.
- JavaScript improves interaction, but the backend always checks permissions, booking ownership and business rules.
- SVG positions are calculated by Python, and text and links are auto-escaped by Jinja; all rooms must be displayed regardless of count, and none may be omitted because of a corridor position.

## Other parts

- `app/static/*.js`: vanilla DOM and event handling; `const` by default, `let` only when reassignment is needed; the staff scripts are initialised separately for each interaction.
- `app/static/*.css`: shared, staff, manager and room-board styles; the CSS order can affect which rules win, so do not reorder them arbitrarily.
- `app/templates/shared/`: the SVG and single-room templates shared by both workbenches.
- `migrations/`: the database upgrade chain; this style refactor added no new schema version, and the old migrations only received comment updates.
- `tests/`: real MySQL integration tests, with the coverage of each file stated at the top. `test_floorplan.py` additionally verifies omitted rooms, coordinate ranges and text escaping.
- `requirements*.txt`: pinned dependencies and test dependencies. The PowerShell start/stop scripts are for local development only; paths and ports must match your own environment.

## How to verify

First prepare a separate empty MySQL test database as described in the README, set `TEST_DATABASE_URL` and run `python -m pytest`. The tests run the database migrations and do not use the day-to-day demo database. Check schema consistency with `flask db check`; JavaScript syntax can be checked with `node --check <file path>`.

This refactoring round follows the courseware's separation of file responsibilities and its template-reuse approach: `COMP3019J_Week3_Flask.pdf` physical pages 30–37 and 64; the basic use of `const`/`let` is on physical page 11 of `COMP3019J_Week6_JavaScript_and_DOM.pdf`. The specific module split and the concurrency handling are this project's own engineering implementation, not original courseware code.
