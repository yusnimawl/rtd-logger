# RTD Logger Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a Raspberry Pi service that logs all configured PT100 channels from boot, provides local Dash live/history/calibration pages, and exports durable measurements as CSV.

**Architecture:** A single acquisition daemon owns SPI/GPIO and writes measurements and control state to SQLite. Dash runs separately, reads persisted data, and issues acknowledged commands through SQLite. Calibration math, persistence, exports, and UI are separate modules with tests.

**Tech Stack:** Python 3, existing `lgpio` and `spidev` driver, SQLite, Dash, Plotly, pytest, systemd.

**Spec:** `docs/superpowers/specs/2026-09-30-rtd-server-design.md`

## Global Constraints

- Log continuously from boot; web experiment controls only set markers.
- On reboot, mark an open experiment interrupted at its last saved sample and resume background logging under a new boot ID.
- Only acquisition accesses SPI and GPIO; preserve the existing BCM CS map and 3-wire PT100 configuration.
- Use UTC storage, Asia/Jakarta display and date-range inputs, inclusive start and exclusive end.
- Persist original conversion, resistance, corrected value, fault, sample/channel, boot, and calibration identifiers.
- Calibration is per channel, linear `corrected = a * original + b`, fits accepted points only, and has independent validation.
- CSV contains all selected interval samples, one row per channel per sample, and graph downsampling never affects exports.
- Never automatically delete data. Storage warning/critical defaults are 20%/10% free.
- Local network service only; no internet exposure.
- Never allow tests to touch live GPIO; supply mocked hardware and simulated mode.

## Review Focus

- GPIO claim or SPI transfer failure: deassert CS, expose the fault, and keep the acquisition process recoverable.
- Power loss during a write: retain committed rows and mark the active experiment interrupted on the next boot.
- Wrong system clock: flag timestamps until synchronization and preserve boot/sample ordering.
- Large requested range or CSV: bound memory and query time without dropping CSV rows.
- Full disk or failed SQLite write: report logging failure rather than imply readings were saved.

---

### Task 1: Extract and test measurement primitives

**Files:** Modify `max31865_logger.py`; create `rtd_logger/__init__.py`, `rtd_logger/sensor.py`; create `tests/test_sensor.py`.

**Interfaces:** `rtd_logger.sensor.rtd_to_celsius(resistance_ohm: float, r0_ohm: float) -> float`; `SensorReading(channel: str, timestamp_utc: str, temperature_raw_c: float | None, resistance_ohm: float | None, fault: str)`.

- [ ] Add numerical reference tests for PT100 conversion around 0, 25, 50 °C and below 0 °C, plus invalid/zero data behavior.
- [ ] Move conversion and the reusable bus/channel measurement classes behind an import-safe module interface without opening hardware at import time.
- [ ] Keep the old script CLI behavior available while delegating sensor code to the package.
- [ ] Run `pytest -q tests/test_sensor.py` and record output.

### Task 2: SQLite repository and continuous acquisition daemon

**Files:** Create `rtd_logger/storage.py`, `rtd_logger/acquisition.py`, `rtd_logger/simulated.py`; create `tests/test_storage.py`, `tests/test_acquisition.py`.

**Interfaces:** `Database(path).initialize()`, `.save_cycle(boot_id: str, readings: list[SensorReading]) -> int`, `.health() -> StorageHealth`; `run_acquisition(database_path, sensor_factory, stop_event)`.

- [ ] Test schema initialization, cycle/sample/channel relationships, UTC fields, WAL/FULL settings, and persistent original values.
- [ ] Test save/reopen behavior, database errors, bounded simulated reads, and that simulation imports without lgpio/spidev.
- [ ] Implement one-second acquisition loop, boot/run identifiers, per-reading timestamps, durable per-cycle commits, fault rows, and health heartbeat.
- [ ] Implement process lock so only one hardware acquisition owner can run.
- [ ] Run targeted tests; hardware remains mocked.

### Task 3: Experiment markers, commands, and restart recovery

**Files:** Modify `rtd_logger/storage.py`; create `rtd_logger/commands.py`; create `tests/test_experiments.py`, `tests/test_commands.py`.

**Interfaces:** `Database.start_experiment(name: str, command_id: str)`, `.stop_experiment(command_id: str)`, `.recover_open_experiment(last_sample_id: int)`, `.enqueue_command(kind: str, payload: dict, command_id: str)`.

- [ ] Test start/stop markers do not pause sampling storage.
- [ ] Test reboot recovery closes open experiment as interrupted at its last saved sample and new boot logging continues.
- [ ] Test command idempotency, acknowledgements, validation, expired pending commands, and only one active experiment.
- [ ] Add event records for experiment actions and service runs.

### Task 4: Calibration fitting, captures, and profiles

**Files:** Create `rtd_logger/calibration.py`; modify `rtd_logger/storage.py`; create `tests/test_calibration.py`.

**Interfaces:** `fit_linear(points: Sequence[CalibrationPoint]) -> CalibrationFit`; `CalibrationPoint(channel: str, original_c: float, reference_c: float, capture_utc: str)`; `CalibrationFit(a: float, b: float, residuals_c: tuple[float, ...], rmse_c: float, max_abs_residual_c: float, min_c: float, max_c: float)`.

- [ ] Test exact/near-linear coefficients, residuals, minimum three distinct values, invalid/faulted/nonfinite samples, exclusions, and extrapolation flags.
- [ ] Implement immutable profile versions, reference metadata, per-channel coefficients, activation/reversion events, and independent validation points.
- [ ] Implement mark-sample capture that freezes latest completed original values and sample age before the user enters reference temperature; reject stale/faulted captures.
- [ ] Block profile activation during active experiment; apply new profile only to future readings and never compound corrections.

### Task 5: Historical queries, plots, CSV export, and storage controls

**Files:** Create `rtd_logger/history.py`, `rtd_logger/exports.py`, `rtd_logger/retention.py`; create `tests/test_history.py`, `tests/test_exports.py`, `tests/test_retention.py`.

**Interfaces:** `query_history(start_local, end_local, channels, corrected_mode, limit)`, `export_csv(start_local, end_local, channels, cutoff_utc)`, `storage_status()`, `preview_delete(cutoff_utc | None)`, `delete_logs(preview_token: str, confirmation: str)`.

- [ ] Test timezone conversion, inclusive/exclusive range boundaries, faults/gaps, channel filters, and bounded graph downsampling preserving extrema.
- [ ] Test complete deterministic CSV rows, UTC/local columns, all rows despite graph sampling, chunked export, spreadsheet formula neutralization, and empty experiment identifiers.
- [ ] Test 20%/10% alerts, failed writes, deletion preview revalidation, active experiment protection, immutable calibration preservation, and audit event.
- [ ] Implement disk/database/WAL usage, cautious remaining-days estimate, non-destructive warning, bounded deletion and gradual space reclamation.

### Task 6: Dash application

**Files:** Create `rtd_logger/web.py`, `rtd_logger/pages/live.py`, `history_page.py`, `calibration_page.py`, `storage_page.py`, `guide_page.py`; create `tests/test_web.py`.

**Interfaces:** Dash reads storage/history APIs and enqueues typed commands; no Dash callback imports or opens sensor bus. Serve configurable host defaulting to `0.0.0.0` for LAN and configurable port defaulting to 8050.

- [ ] Test app creation in simulated mode, input validation, no hardware initialization from web imports, date range filtering, command acknowledgement states, and critical health visibility.
- [ ] Implement live graph/tables and experiment marker controls; commands become success only after acquisition acknowledgement.
- [ ] Implement History controls and Plotly graph with gaps and downsampling notice, and exact-range CSV download.
- [ ] Implement calibration wizard with settling guidance, captured evidence, fit/validation review, activation/revert controls.
- [ ] Implement storage dashboard, guarded clear flow requiring typed `DELETE`, and inline guide.

### Task 7: Service packaging, setup guide, and Colab example

**Files:** Create `systemd/rtd-acquisition.service`, `systemd/rtd-web.service`, `requirements.txt`, `README.md`, `docs/COLAB.md`; update `WIRING.md` links as needed.

- [ ] Document dependency installation, SPI enablement, service installation, LAN URL, simulation mode, backup/restore, and fault recovery.
- [ ] Document calibration procedure for stirred bath from room temperature to 50 °C, independent validation, traceable reference metadata, and accuracy limitations.
- [ ] Add Colab notebook/script example for loading CSV, timezone-aware filtering, experiment grouping, faults/gaps, pivoting channels, and plotting raw/corrected values.
- [ ] Confirm unit tests use mocked sensor factory and never require live GPIO.

### Task 8: End-to-end verification and review corrections

**Files:** Modify integration points and docs only as findings require; create `tests/test_end_to_end.py`.

- [ ] Test simulated boot logging, experiment markers, calibration capture/profile application, range query, CSV download content, process restart recovery, and storage alert flow.
- [ ] Run `pytest -q` and record result; run CLI help and simulated server smoke check.
- [ ] Fix integration issues, update operational documentation, and have an independent Sol reviewer inspect the complete diff against the spec.
- [ ] Report real hardware steps still requiring a Pi, MAX31865 boards, and reference thermometer.
