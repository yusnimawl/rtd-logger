# Task 1: Extract and test measurement primitives

Read the full design spec at `docs/superpowers/specs/2026-09-30-rtd-server-design.md` and approved implementation plan at `docs/superpowers/plans/2026-09-30-rtd-server.md`.

Implement Task 1 only: extract temperature conversion and reusable sensor/bus measurement code from `max31865_logger.py` into import-safe package code. Do not open GPIO/SPI on import. Preserve current script CLI behavior. Add meaningful pytest coverage for PT100 conversion around 0, 25, and 50 C and below 0 C, including invalid/zero data handling. Use `SensorReading(channel, timestamp_utc, temperature_raw_c, resistance_ohm, fault)` as the record shape. Follow TDD and report RED and GREEN evidence. Do not add dependencies or edit later-task components.

Create `rtd_logger/__init__.py`, `rtd_logger/sensor.py`, and `tests/test_sensor.py`; modify `max31865_logger.py` as needed. Inspect existing code first. If a plan detail is technically incorrect or a meaningful choice is unspecified, report the issue before guessing. Run the focused pytest only if pytest is available in the environment; do not install dependencies. Self-review your changes.

There is no Git executable/repository here, so do not attempt commits. The controller will send a separate reviewer after your report. Do not dispatch agents yourself.

Write your detailed report to `docs/superpowers/plans/task-1-report.md`, including changed files, tests and exact outputs, self-review, concerns, and status. Reply with status, one-line test summary, concerns, and report path.
