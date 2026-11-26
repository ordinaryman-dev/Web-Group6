# Room Allocation Strategy and Thresholds

## Purpose of the change

At low pressure, rooms continue to be rotated so that the lowest-numbered rooms are not allocated all the time; at high pressure, smaller contiguous gaps are used first, reducing the case where short bookings fragment long gaps and prevent subsequent long-stay bookings from being accommodated.

This is a two-objective heuristic and does not guarantee a global optimum under all unknown future requests. The default 70% is the project's initial parameter and is inspired by [Clock PMS's two-mode room allocation and 70% example](https://clockhs.freshdesk.com/en/support/solutions/articles/9000239321-auto-room-allocation-models). The contiguous-gap ordering in this project is our own engineering implementation and is not equivalent to that product's Dense algorithm.

## How the mode is chosen for each booking

First filter the candidate rooms of the selected room type that can cover the whole `[check-in date, check-out date)` with a single room. Operational availability, maintenance, already-occupied room nights, overdue check-outs and same-day housekeeping checks continue to apply.

For each night, calculate:

`booking pressure = (rooms occupied by existing valid bookings + 1 new room for this booking) / sellable rooms of that room type on that night`

The maximum across the nights of this stay is taken as the pressure; it is not the average over the whole stay, nor the average across all room types in the hotel. The numerator counts confirmed and checked-in bookings, with rooms de-duplicated; when replacing or rescheduling, the original booking is excluded and this booking's one room is counted. Under the existing availability rules, guests whose expected departure date is earlier than this check-in date but who have not yet checked out continue to occupy capacity.

The denominator is calculated from the physical rooms' operational dates, deducting valid maintenance for that night; overlapping maintenance is deducted only once. Rooms that are still dirty on the day cannot be sold immediately and do not count towards that day's sellable capacity. When maintenance conflicts with an existing booking, the existing booking remains a commitment, so pressure may exceed 100%, which enters the high-pressure strategy; actual allocatability is still determined by the candidate checks. When there is no sellable capacity, the room type is treated as full.

Suppose a room type has 20 sellable rooms and existing bookings on three nights are 9, 12 and 13 rooms respectively; after counting this booking they are 50%, 65% and 70%, so the peak reaches 70% and gap matching is used.

- Pressure `< 0.70`: balanced mode.
- Pressure `>= 0.70`: contiguous-gap matching mode.

This is an ordering strategy calculated independently for each booking; it does not maintain a persistent hotel-wide "low season / high season mode". When there is only one candidate room, no mode comparison is needed and the full availability and locking checks apply directly.

## Ordering in the two modes

Balanced mode keeps the original order:

1. Lower room-night load first.
2. Rooms that have never been successfully allocated first.
3. Earlier most recent successful allocation first.
4. If still tied, ascending database room ID.

Load = room nights actually occupied in the last 30 days + valid booked room nights from today onwards. The future part is not limited to fourteen days and is not accumulated by booking count or number of guests.

Contiguous-gap matching mode adds the following comparisons before the above order:

1. Gaps with a definite end boundary come before open gaps with no future end boundary.
2. For finite gaps, compare `nights remaining before check-in + nights remaining after check-out`; fewer is better.
3. If the remaining nights are equal, prefer leaving a single contiguous gap, avoiding a split into two fragments.
4. If still equal, order by load, rotation time and ID as in balanced mode.

The gap start boundary is the later of today, the operational start date, the day after the previous occupied room night, and the end date of earlier maintenance; the end boundary is the earlier of the next occupied room night, the start date of subsequent maintenance, and the end-of-operations date. Scattered empty nights must not be added together, and the fourteen-day query boundary must not be mistaken for real occupancy.

When there is no future end boundary, do not invent a fourteen- or thirty-day end date. Such open gaps are placed after finite gaps and compared with each other by the number of empty nights left before check-in, then by the number of remaining fragments and by load and rotation.

For example, for two rooms of the same room type, room A is free for seven consecutive nights from the same day and room B for five. Under high pressure, a three-night booking is allocated to B first, which preserves A's full seven nights for later bookings. Under low pressure, balanced usage continues to be preferred; fragmentation risk can therefore still exist below the threshold.

## Entry points and concurrency conventions

Online booking, staff automatic walk-in, maintenance reassignment, and post-approval room-type changes and reschedules all reuse `app/allocation.py`. When staff explicitly specify a room, that room is still respected; for same-room-type reschedules the original room is preferred if it remains available for the whole stay. Extensions of checked-in stays keep the original room and do not re-select it.

After ordering, a MySQL/InnoDB row lock on the room is requested; once the lock is acquired, availability, pressure, gaps and ordering are re-checked. If the preferred room changes, `AllocationRetry` is raised, the whole transaction rolls back and is retried in a new Session. Locks must not be held on the old candidate and then tried room by room.

The original and target rooms are still locked in ascending room ID order; the room-type shared lock, the `(room_id, stay_date)` unique constraint, limited retries on 1213/1205, price snapshots and whole-transaction commit/rollback are all preserved. Pressure is an ordering basis and cannot replace the database constraints that prevent double occupancy.

## How to change the threshold

The configuration item is `ALLOCATION_DENSE_THRESHOLD`, with a default of `0.70`, meaning 70%. The environment variable is read when the application starts; a Flask configuration passed explicitly in code can override the environment variable.

The validated threshold is passed to Sessions with the application's database engine, so web requests and background approval threads using that engine share the same setting without relying on a Flask request context. A separately created engine without the application configuration uses the default 70%.

PowerShell example:

```powershell
$env:ALLOCATION_DENSE_THRESHOLD = "0.75"
python -m flask --app app run --host 127.0.0.1 --port 5000
```

The new threshold takes effect after the existing service is restarted; every booking in the new process uses the new threshold. Without the environment variable it falls back to the default 70%. You can also set the variable before running the existing `run_dev.ps1`; that script does not override it.

The permitted range is 0 to 1; use `0.75`, not `75`. `0` means always use gap matching; `1` means switch only when projected pressure reaches 100% or higher. Invalid numbers, NaN and infinity are rejected at start-up.

No database migration is needed. The manager page's existing "actual occupied room nights / historical sellable room nights" report definition remains unchanged, and this historical occupancy rate must not be used directly as the allocation switch.

## Verification for this change

On 2026-11-24 the full regression was run against an isolated MySQL instance, with 153 tests passing; `flask db check` found no pending schema changes. The tests cover threshold boundaries, counting this booking, ignoring replaced bookings, five-night and seven-night gaps, stays spanning two weeks, maintenance and operational boundaries, open gaps, original-room and manual preferences, staff automatic allocation, pressure changes after locking, concurrent allocation and invalid configuration.

## Suggested commit message

```text
Switch the allocation strategy at 70% booking pressure, balancing rotation and contiguous gaps

Purpose: preserve even room usage at low pressure and reduce long-stay rejections caused by short bookings fragmenting long gaps when bookings are tight.

- Use the peak booking occupancy rate across the nights of this stay for the same room type, counting this booking's one room; exclude the original booking on reschedule to avoid double counting
- Below 70% keep room-night load and longest-unallocated rotation; at 70% pick the best-matching contiguous gap first, then compare remaining fragments, load, rotation and ID
- Gap boundaries cover adjacent room nights, maintenance and operational dates, without truncating to fourteen days; open gaps do not invent an end date
- Online and staff automatic allocation share the new ordering, while preserving manual room choice, original-room preference for same-room-type reschedules and all database concurrency protections
- Adjust the threshold via the ALLOCATION_DENSE_THRESHOLD environment variable, default 0.70; for example set 0.75 and restart the service, with the 0-1 range validated at start-up
- The threshold is passed with the engine, compatible with independent background Sessions; the full MySQL regression passed 153 tests and the schema check passed
```
