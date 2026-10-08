# Task 8 end-to-end regression report

Added `tests/test_end_to_end.py` using a fake sensor and temporary SQLite database. The test covers acquisition writes, calibration captures/profile validation, queued calibration activation and experiment start/stop acknowledgements through `run_acquisition`, history and CSV results, recovery after a new boot through a second acquisition startup, and a persisted storage-write failure surfaced by the storage status API.

The queued commands are inserted from the fake sensor read hook, after `start_run` expires stale commands and before the sampling cycle is committed and command processing runs. This keeps the test deterministic without threads, sleeps, GPIO, or Dash.

`python -m compileall -q rtd_logger tests` passed. `python -m pytest -q` cannot run because pytest is not installed (`No module named pytest`). No dependencies were installed. The integration test is therefore present and reviewed, but its runtime result remains unverified in this environment.
