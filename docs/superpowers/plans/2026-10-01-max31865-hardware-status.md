# MAX31865 Hardware Status Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show real-time per-channel MAX31865 register communication separately from RTD-input health, including while no RTD is attached.

**Architecture:** Acquisition remains the sole SPI/GPIO owner. Each channel gets a read-only config-register verification in the sampling cycle; its result is stored in the same reading row. Dash reads that persisted status and renders a Hardware tab without touching hardware.

**Tech Stack:** Python, existing MAX31865 driver, SQLite migration, Dash, pytest with mocked buses.

**Spec:** `docs/superpowers/specs/2026-10-01-max31865-hardware-status-design.md`

---

## File map

- `rtd_logger/sensor.py`: add a defaulted `SensorReading.ic_status` and a read-only config-register check on `Max31865`.
- `rtd_logger/acquisition.py`: capture each sensor's check result on the same cycle; use `UNKNOWN` for sensor implementations without the diagnostic method.
- `rtd_logger/storage.py`: migrate `readings.ic_status` with default `UNKNOWN` and persist it atomically with each reading.
- `rtd_logger/hardware_status.py`: pure RTD-input advisory classification from IC status, fault, and resistance.
- `rtd_logger/web.py`: show the latest IC and RTD-input statuses in a one-second Hardware tab.
- `tests/test_sensor.py`, `tests/test_acquisition.py`, `tests/test_storage.py`, `tests/test_web.py`: add mocked-driver, migration, persistence, classification, and page-provider coverage.
- `README.md`: mention the Hardware tab and its limits.

## Task 1: Acquire and persist IC register status

**Files:** modify `rtd_logger/sensor.py`, `rtd_logger/acquisition.py`, `rtd_logger/storage.py`; tests in `tests/test_sensor.py`, `tests/test_acquisition.py`, `tests/test_storage.py`.

- [ ] Add `ic_status: str = "UNKNOWN"` to `SensorReading` so existing five-argument test and call sites remain compatible.
- [ ] Add `Max31865.check_ic() -> str`: read `REG_CONFIG`; return `IC OK` only when `(readback & ~CFG_FAULT_CLEAR) == self.config`, `CHECK FAILED` for a returned mismatch, and `BUS ERROR` if the register read raises. Do not write registers in this diagnostic.
- [ ] In acquisition, read the normal temperature first, then call `check_ic()` when available. Catch a diagnostic exception as `BUS ERROR` without replacing the temperature fault or stopping other channels. For fake/simulated sensors without `check_ic`, persist `UNKNOWN`.
- [ ] Add `ic_status TEXT NOT NULL DEFAULT 'UNKNOWN'` to new `readings` schemas. Add `_migrate_hardware_status_schema(conn)` after existing migrations; if the column is missing, run `ALTER TABLE readings ADD COLUMN ic_status TEXT NOT NULL DEFAULT 'UNKNOWN'`.
- [ ] Include `ic_status` in `save_cycle`'s explicit `INSERT INTO readings` column/value lists so it commits atomically with the sample. Accept only `IC OK`, `CHECK FAILED`, `BUS ERROR`, or `UNKNOWN`; reject other values before commit.
- [ ] Test matching/mismatching config register values and a raised bus exception with a fake bus. Test default `UNKNOWN`, saved IC status, and migration of a database created before this column existed. Test that acquisition preserves a reading while saving its diagnostic status.
- [ ] Run the targeted tests: `python -m pytest -q tests/test_sensor.py tests/test_acquisition.py tests/test_storage.py`. Expect all targeted tests to pass.

## Task 2: Present separate IC and RTD-input statuses

**Files:** create `rtd_logger/hardware_status.py`; modify `rtd_logger/web.py`, `README.md`; tests in `tests/test_web.py`.

- [ ] Implement `classify_rtd_input(reading, minimum_ohm=90.0, maximum_ohm=130.0) -> str` as a pure helper. If IC status is not `IC OK`, return that the RTD input cannot be assessed. Preserve `FAULT ...` and `NO DATA` as explicit states. Return `outside expected PT100 range—probe absent, wiring, or module configuration may need checking` for a finite resistance outside 90–130 Ω; return `electrically plausible (advisory)` inside that band. Missing values without a specific fault return `no RTD reading`.
- [ ] Include `ic_status` in `_latest_readings(db)` and show it with channel, RTD-input classification, resistance, raw fault, and per-channel UTC check time.
- [ ] Add a Hardware tab. Its page explains that `IC OK` confirms register communication only and that the RTD classification is advisory. Refresh the table from saved rows on the existing one-second interval. If acquisition health is stale, display `STALE` with the last saved check time instead of presenting it as live.
- [ ] Add helper tests for no probe/open-input-like values, in-band PT100 resistance, explicit MAX31865 faults, IC mismatch, bus error, and unknown/stale states. Test latest readings include `ic_status`; if Dash is importable, assert the app exposes the Hardware tab while leaving hardware imports lazy.
- [ ] Update README's web feature description to state what IC status confirms and what it cannot prove.
- [ ] Run the targeted tests: `python -m pytest -q tests/test_web.py tests/test_sensor.py tests/test_storage.py`. Expect all targeted tests to pass.

## Final review

- [ ] Run `python -m compileall -q rtd_logger tests` and the full `python -m pytest -q` suite.
- [ ] Use mocked SPI only; do not run register checks against live hardware as a test. On-device manual verification is the existing service plus the Hardware tab while the physical RTD is absent, followed by checking a known-good RTD near room temperature.
- [ ] Have Sol inspect the diff against the design and confirm that the web process never imports or accesses GPIO/SPI and that no absent probe is reported as a dead IC.
