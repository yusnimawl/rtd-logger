# Task 3 implementation report: experiment markers, commands, and recovery

## Status

**Implemented.** Added durable experiment markers, a validated and typed SQLite command queue, command acknowledgement states, event records, acquisition-loop command draining, pending-command expiry on service restart, and experiment recovery when the OS boot ID changes. Sampling remains continuous while an experiment starts or stops.

## Changed files

- `rtd_logger/commands.py` defines typed command kinds and states, the immutable `Command` acknowledgement view, and strict payload validation for experiment start/stop and the later clear-logs command shape.
- `rtd_logger/storage.py` adds experiment, command, and event tables; calibration profile association is nullable. A partial unique index permits only one active experiment. `start_experiment` records the greatest saved sample ID as the marker boundary; recovery considers only later sample IDs. A Task 3 schema migration safely adds this boundary to earlier databases and sets existing experiments' boundary to the current maximum so a prior sample cannot be mistaken for a post-start sample.
- Direct and queued operations share the globally unique `commands.command_id` namespace. Reusing an ID for the same action and normalized payload returns its acknowledgement/result; changing its action or payload is rejected. Command application and acknowledgement share a transaction. The queue records pending/succeeded/failed/expired states, timestamps and results, and offers typed reads through `get_command`.
- Startup expires commands left pending by a prior acquisition process and distinguishes a same-OS-boot service restart from a new boot using latest inserted `service_runs.rowid`, which is stable across wall-clock corrections. After a new OS boot, recovery ends an open experiment at the latest saved sample strictly after its recorded start boundary. If no such sample exists, the end time/sample stay null and the event labels that evidence unavailable. Service run start/stop and experiment actions/recovery are recorded as events.
- `rtd_logger/acquisition.py` drains newly submitted commands inside the existing acquisition loop. It starts/recoveries the run before sampling and preserves existing stop-event, sensor cleanup, lock, and storage error handling behavior.
- `tests/test_experiments.py` covers marker start/stop while cycles continue, nullable calibration association, active-experiment exclusivity, and recovery at a post-start sample only.
- `tests/test_commands.py` covers typed acknowledgements, action/payload-bound global command IDs, queued stop acknowledgement, validation, restart expiry, migration from the earlier Task 3 schema, insertion-order boot selection under clock correction, pre-start-only recovery, and continued acquisition after reboot recovery.

## Verification

Compilation:

```text
$ python -m compileall -q rtd_logger tests
# exit 0; no output
```

Manual repository and restart checks:

```text
$ python - <<'PY'
# Temporary SQLite DB checks for: 3 saved readings spanning start/stop markers;
# start/stop event rows; typed and idempotent command acknowledgement; conflicting
# duplicate ID rejection; invalid name rejection; pending command expiry on run
# restart; active marker retained for same boot; and interruption at the latest
# saved timestamp after a new boot ID.
PY
manual command validation, idempotency, expiry, markers, events, and boot recovery: PASS
```

Manual bounded acquisition check:

```text
$ python -m compileall -q rtd_logger tests && python - <<'PY'
# A two-cycle fake sensor enqueues a start command during its first read.
# The next loop acknowledges the command while both cycles remain persisted.
PY
compile and bounded acquisition command-drain/storage-continuity: PASS
```

Follow-up manual review checks:

```text
$ python -m compileall -q rtd_logger tests
# exit 0; no output

$ python -m compileall -q rtd_logger tests && python - <<'PY'
# Temporary DB checks for pre-start sample exclusion and positive post-start
# recovery; direct/queued command ID collisions; queued stop acknowledgement;
# insertion order despite edited wall-clock timestamps; migration and repeated
# initialize; and two saved acquisition cycles after new-boot recovery.
PY
manual boundary recovery, global command IDs/acknowledgements, insertion-order boot detection, migration, and post-recovery acquisition: PASS
```

Pytest was not run, as requested for this task; the regression tests were added but remain unexecuted. No dependency was installed. Hardware was not accessed. Git is unavailable in this environment, and no commit was attempted.

## Self-review and limitations

Experiment marker operations touch experiment, command and event rows, so acquisition continues writing every cycle. Queue application and its acknowledgement/event share one SQLite transaction; a global command ID binds one normalized action and payload. Same-boot process restarts preserve an active marker, while an OS boot ID change closes it only at a committed sample strictly after the marker boundary. When there is no such sample, the record stays timestamp-null rather than inventing an outage time. Existing early Task 3 databases are migrated in place; their prior samples are excluded by setting the boundary to the maximum sample ID present at migration time. Service-run selection uses insertion-order `rowid`, so wall-clock corrections do not change which boot is compared.

`clear_logs` has validated queue shape and lifecycle support, but execution is intentionally deferred to the planned retention task; a clear command submitted now is acknowledged as failed with an unsupported-command result. SQLite WAL/FULL and the existing per-cycle save path are unchanged. Tests and real power-cut behavior still need validation in a pytest-enabled environment and on the target Pi.
