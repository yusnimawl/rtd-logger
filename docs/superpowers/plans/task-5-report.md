# Task 5 implementation report: history, CSV export, and storage controls

## Status

Implemented the Task 5 repository operations and focused pytest coverage. The APIs accept an explicit `Database` instance and are ready for a later Dash layer to call.

## Changed files

- `rtd_logger/history.py` adds `to_utc`, `validate_range`, `query_history`, and `downsample`. Naive history inputs mean Asia/Jakarta by default; explicit timezone-aware inputs are converted to UTC. Queries use `[start,end)`, deterministic timestamp/sample/channel order, optional channel filters, and original/corrected/both graph series. Two bounded-memory SQLite passes summarize the full requested range rather than returning only its earliest rows. Rows contain segment and gap markers so faults, gaps over 2.5 seconds, and boot changes cannot be drawn as one continuous line. Per-channel/segment bins retain their extrema and all break markers. If the requested point budget cannot hold those candidates, the API raises `ValueError` with guidance to raise the budget or narrow the selection; it never globally thins extrema. The standalone `downsample` helper uses a sample ID when available and a stable input index when graph rows do not carry sample IDs.
- `rtd_logger/storage.py` canonicalizes each accepted UTC reading timestamp to six-digit microsecond ISO text ending in `Z`, so UTC offsets with equivalent spellings compare and order consistently. New databases request SQLite incremental auto-vacuum before table creation.
- `rtd_logger/exports.py` adds `export_csv`, which yields the fixed header and every matching row as bounded chunks in timestamp/sample/channel order. It captures a maximum sample ID before iteration, converts local time to Asia/Jakarta, uses a 24-hour renewable export lease, and closes the lease when the generator finishes or closes. CSV text columns are neutralized against spreadsheet formula prefixes.
- `rtd_logger/retention.py` adds `storage_status`, `preview_delete`, and `delete_logs`. Status reports filesystem free space, DB/WAL size, oldest row, failed-write health, 20%/10% alerts, and a remaining-days estimate only after at least 24 hours of positive observed database growth. Alert state transitions are persisted as events, with no repeated event when the level is unchanged. A preview has a ten-minute token lifetime and captures row count, affected time span, relevant experiment markers, and maximum sample ID. Execution requires exact `DELETE`, revalidates the fixed preview selection, rejects active experiment/export overlaps, deletes in short configurable batches, preserves calibration evidence, records partial-experiment and deletion success/failure audit events, and attempts a passive WAL checkpoint plus a small incremental-vacuum step. Cleanup examines only sampling-cycle IDs touched by the current deletion batch.
- `rtd_logger/storage.py` stores non-FK numeric experiment start/end boundaries alongside the FK marker IDs. Stopping an experiment records the latest saved sample as its end boundary. Retention may null an FK when that sample is removed while preserving numeric boundaries, so surviving historical rows still resolve to the correct experiment. Recovery uses the durable start boundary when the nullable FK marker is absent.
- `tests/conftest.py`, `tests/test_history.py`, `tests/test_exports.py`, `tests/test_retention.py`, and `tests/test_experiments.py` add range/timezone, filter/fault/gap, multi-channel extrema and insufficient-budget, full-interval aggregation, boot breaks, complete CSV, cutoff, formula neutralization, threshold/estimate/alert transitions, failed-write, expiration/revalidation, active-experiment/export, batch progress, batch/final-audit failure cleanup, durable marker recovery, partial boundary preservation, and calibration-preservation coverage.

## Verification

Compilation:

```text
$ python -m compileall -q rtd_logger tests
# exit 0; no output
```

Manual checks:

```text
canonical UTC ingestion, half-open history range, fault line breaks,
60-row extrema downsampling bounded to 20 points, complete chunked CSV with
local timestamps, explicit UTC cutoff validation, formula neutralization,
active export lease protection, ten bounded deletion batches, fixed preview
sample cutoff, audit event, and storage status: PASS
```

```text
partial historical experiment deletion event and marker preservation: PASS
```

```text
full-interval 240-row aggregation within budget; too-small budget rejection;
per-channel extrema; stop boundary association in History and CSV; boot break;
partial deletion boundary preservation; touched-cycle-only cleanup; callback
failure and final-audit failure logging with maintenance-lease release; direct
downsample rows without sample IDs; durable-boundary recovery; alert transition
de-duplication: PASS
```

Pytest was not run and no packages were installed, as required by the brief. Hardware was not accessed. No Git or commit operation was attempted.

## Limits

The repository operation performs deletion synchronously but commits after each bounded batch and exposes an optional progress callback. Task 6 should route the Clear Logs UI request through the acquisition command/maintenance owner so acquisition remains the priority; the direct repository API remains available for that owner and controlled maintenance callers. A maintenance lease blocks new exports/deletions, renews per batch, and expires after 30 minutes if the process exits unexpectedly; export leases expire after 24 hours and renew on each chunk. Newly initialized databases can use incremental auto-vacuum. Existing databases do not acquire that page layout without a separate migration, and no full rewrite is attempted. The reported reclaimed byte count measures DB plus WAL size reduction after the incremental checkpoint/vacuum attempt; SQLite may retain freed pages for later reuse, so it is distinct from the number of deleted rows.
