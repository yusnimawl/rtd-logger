# Task 2: SQLite repository and continuous acquisition daemon

Read the full design spec and approved implementation plan, especially Tasks 2 and 3 plus the global constraints. Task 1 is complete: import-safe sensor primitives are in `rtd_logger/sensor.py`; use `SensorReading(channel, timestamp_utc, temperature_raw_c, resistance_ohm, fault)` and `Max31865` / `Max31865Bus` there.

Implement Task 2 only. Create `rtd_logger/storage.py`, `rtd_logger/acquisition.py`, and `rtd_logger/simulated.py`; create tests in `tests/test_storage.py` and `tests/test_acquisition.py`. Keep GPIO/SPI ownership inside acquisition. The Dash process must not be needed for logging. Start with a clearly injectable sensor factory, and provide simulation that needs no GPIO library and can produce deterministic readings.

Required repository interface: `Database(path).initialize()`, `.save_cycle(boot_id: str, readings: list[SensorReading]) -> int`, `.health() -> StorageHealth`. Required loop interface: `run_acquisition(database_path, sensor_factory, stop_event)`. Use SQLite WAL and synchronous FULL, UTC storage, durable per-cycle transactions, cycle/sample/channel relationships, run/boot identifiers, per-reading timestamps, fault rows, and health heartbeat. Implement a process lock so only one hardware acquisition owner can run. Preserve every channel's original temperature/resistance/fault; do not yet add experiment commands or calibration logic (later tasks).

Tests should verify schema/init, cycle relationships, UTC fields, PRAGMA settings, save/reopen persistence, database write error visibility, injectable bounded simulated reads, and no hardware library imports in simulation mode. Existing environment lacks pytest. Do not install dependencies; still add meaningful pytest cases and run any verification that does not require installation. Do not touch unrelated logger/guide files. No Git exists, so do not attempt commits or spawn agents.

Self-review and write a detailed report to `docs/superpowers/plans/task-2-report.md`, including exact commands/output and limitations. Treat schema/API compatibility with Task 1 as important. Return a short status and report path.
