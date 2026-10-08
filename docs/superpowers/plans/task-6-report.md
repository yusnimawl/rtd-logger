# Task 6 implementation report: Dash application and acquisition-owned controls

## Status

Implemented the Task 6 web layer and addressed the scoped review findings. Added focused tests and retained the Task 6 constraints: no pytest run, package installation, Git operation, or hardware access.

## Changes

- `rtd_logger/web.py` creates Dash lazily. Importing the module never imports or initializes GPIO/SPI. `create_app` gives an actionable missing-dependency error. `RTD_DATABASE`, `RTD_HOST` (default `0.0.0.0`), and `RTD_PORT` (default `8050`) configure the service. POSTs check Origin against Host. `/healthz` reports `acquisition_stale` independently from `storage_write_failed`.
- The Live page shows the latest saved original/corrected values, resistance, timestamps, and fault per channel, alongside acquisition freshness and database write status. Selectable traces preserve gaps.
- The History page uses Asia/Jakarta ranges and provides Today, Last hour, and Last 24 hours shortcuts. The Plotly graph and streaming CSV link use the same range and channels; exports remain full-resolution. The CSV iterator uses a timestamp/sample cursor, and the chunk-size-one regression test exercises several channels with equal timestamps to check that no rows are skipped.
- Calibration and reversion are acquisition-owned typed commands (`activate_calibration`, `revert_calibration`). Command validation rejects malformed fields. The calibration state mutation, audit event, and command acknowledgement share one SQLite transaction. Replays use the command ID and prior audited events to return an idempotent result. Activation validates every selected channel before making any mutation, so a failing channel cannot leave earlier channels activated. The UI polls the durable command state.
- Calibration and reversion channel controls are populated immediately for T01–T16 and remain available after capture success or failure. Live and History options initialize before graphing and refresh independently from the configured channel list plus saved channel names, so both selectors remain useful before any graph callback runs. Saved profile options refresh from the database. Probe, module, and wiring identity fields are separate for each channel. The guided workflow shows frozen-capture age, fault, window spread and drift, lists saved fit/validation point IDs with their actual roles, and shows fit and independent-validation results before activation.
- Clear Logs remains acquisition-owned. Each call deletes at most one bounded batch after a committed acquisition cycle. If a later batch fails or hits a guard, the job becomes failed, a partial-deletion event records the already deleted count, the maintenance lease is released, and the command is acknowledged as failed with progress. Restart expiry releases the lease and records interruption.
- The Guide explains sensor fault messages and checks, Colab CSV steps, continuous logging, experiment markers, backups, and power-loss limits.
- `requirements.txt` declares Dash and Plotly. `tests/test_web.py` includes optional-route tests with explicit skips when dependencies are absent, and dependency-independent checks for hardware-lazy imports, calibration view/evidence helpers, command processing, health fields, CSV pagination, and deletion failure cleanup.

## Verification

Compilation:

```text
python -m compileall -q rtd_logger tests
exit 0; no output
```

Manual checks:

```text
compileall and hardware-lazy imports: PASS
lazy imports, calibration summaries/identities, multi-channel chunk_size=1 CSV,
latest table, durable activation/reversion, full channel choices and evidence roles: PASS
atomic multi-channel activation rejection with no partial active state or activation audit: PASS
initial/refresh Live and History choices include configured and stored channels: PASS
incremental deletion failure: command failed, 500-row partial audit,
failed job, lease released: PASS
optional web dependency error: PASS
```

Pytest was not run as instructed. Dash and Plotly were not installed, so Dash callback rendering and Flask route execution were not manually exercised. Their tests are present for an environment with the declared dependencies.

## Remaining runtime verification

Run `pytest -q tests/test_web.py tests/test_commands.py tests/test_exports.py` in an environment with the declared dependencies. Run the simulated service and exercise the Dash callbacks there. Hardware remains outside this task's verification scope.
