# Task 2 implementation report: SQLite storage and acquisition

## Status

**Implemented.** Added the SQLite repository, continuous acquisition loop, deterministic bounded simulation sensors, and focused pytest coverage. Pytest could not execute because it is not installed in this environment; no dependency was installed.

## Changed files

- `rtd_logger/storage.py` defines `Database(path)`, `StorageHealth`, schema initialization, service-run records, atomic sampling-cycle writes, per-reading UTC validation, and health/error tracking. SQLite uses WAL mode, sets `synchronous=FULL`, and enables `foreign_keys=ON` on every connection. Every operation commits or rolls back and closes its connection. Health reports missing/old heartbeat as stale and failed writes as unhealthy. Each cycle and its channel readings commit together; faulty readings retain null values and their fault text.
- `rtd_logger/acquisition.py` implements `run_acquisition(database_path, sensor_factory, stop_event)` with a one-second monotonic schedule, one UTC timestamp per sequential sensor reading, OS boot and process run identifiers, sensor cleanup in nested `finally` blocks, and an advisory process lock held for the acquisition lifetime. Sensor factory objects expose `name` and `read()`. Storage failures are logged with a traceback and explicit unsaved-reading wording, while the loop continues collecting; repository health records errors when SQLite remains writable and otherwise the heartbeat becomes stale.
- `rtd_logger/simulated.py` offers deterministic, finite sensor instances and a zero-argument factory without importing `lgpio` or `spidev`.
- `tests/test_storage.py` covers initialization, WAL/FULL/foreign-key configuration, cycle/run/channel relationships, UTC data, retained original values, fault rows, atomic rollback, visible database errors, invalid foreign-key rejection, and stale/error health.
- `tests/test_acquisition.py` covers bounded deterministic acquisition and expected temperature ramp, completed run metadata, simulation import isolation, lock rejection, and sensor cleanup when run start/stop persistence fails.

## Verification

Exact requested test command:

```text
$ python -m pytest -q tests/test_storage.py tests/test_acquisition.py
/usr/bin/python: No module named pytest
```

Compilation:

```text
$ python -m compileall -q rtd_logger tests
# exit 0; no output (final rerun after all review fixes)
```

Manual checks:

```text
$ python -c 'import sys, rtd_logger.simulated; assert "lgpio" not in sys.modules and "spidev" not in sys.modules; print("simulation import isolation: PASS")'
simulation import isolation: PASS

$ python -c 'import tempfile,pathlib,sqlite3; from rtd_logger.storage import Database; from rtd_logger.sensor import SensorReading; p=pathlib.Path(tempfile.mkdtemp())/"x.db"; d=Database(p); d.initialize(); i=d.save_cycle("b",[SensorReading("CH1","2026-09-30T00:00:00Z",23.0,109.0,"")]); c=sqlite3.connect(p); assert c.execute("pragma journal_mode").fetchone()[0].lower()=="wal"; assert c.execute("pragma synchronous").fetchone()[0]==2; assert c.execute("select cycle_id,channel,temperature_raw_c from readings").fetchone()==(i,"CH1",23.0); assert Database(p).health().healthy; print("storage WAL/FULL, persistence, health smoke: PASS")'
storage WAL/FULL, persistence, health smoke: PASS
```

A separate acquisition smoke check used two simulated sensors and a bounded stop event; it confirmed three persisted cycles, correct ordering, completion fault rows after the configured read count, and a closed service-run record:

```text
manual storage and acquisition smoke: PASS
```

## Self-review and limitations

`SensorReading` is imported directly from Task 1 and its channel, timestamp, original temperature, resistance, and fault fields are persisted without calibration changes. UTC timestamps must include an explicit zero offset; naive or non-UTC values reject and roll back the full cycle. The process lock uses `fcntl`, appropriate for the Linux Raspberry Pi target.

The repository currently has no independent SQL migration framework; initialization creates the Task 2 schema with `IF NOT EXISTS`. Hardware behavior was not exercised and no GPIO or SPI library was needed. Pytest assertions are present but remain unexecuted here because pytest is unavailable. A persistent disk failure cannot itself be represented durably in SQLite; acquisition logs each failed save and the stale heartbeat signals loss of health when the database cannot record its error.

## Sol review follow-up

All six requested findings were addressed:

1. The acquisition test now checks that repeated CH1 readings rise with the simulator's configured temperature step.
2. All repository operations, including the main `save_cycle` transaction and its follow-up error update, use a transaction context that explicitly closes its connection, including exception paths. Connection setup also closes if a PRAGMA fails.
3. Failed cycle writes emit a Python error log stating that readings were not persisted. `StorageHealth` marks missing/old heartbeat as stale and database-recorded write errors as unhealthy.
4. Sensor closure runs even if `start_run` or `stop_run` raises. Every sensor close is attempted, and the acquisition lock is released in an outer `finally`.
5. `PRAGMA foreign_keys=ON` is set on each connection; the storage tests include an invalid run relationship.
6. A duplicate-channel cycle triggers a write failure while the database remains writable, and the test checks the persisted error health state.

The subsequent generator edge case is also addressed: acquisition now appends factory results one at a time, so the outer cleanup path retains and closes sensors yielded before the factory raises. `tests/test_acquisition.py` includes a regression test for this partial factory failure.

Exact post-review verification:

```text
$ python -m pytest -q tests/test_storage.py tests/test_acquisition.py
/usr/bin/python: No module named pytest

$ python -m compileall -q rtd_logger tests
# exit 0; no output

$ python - <<'PY'
import pathlib, sqlite3, tempfile
from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database
from rtd_logger.acquisition import run_acquisition
from rtd_logger.simulated import sensor_factory
p = pathlib.Path(tempfile.mkdtemp()) / 'store.db'
d = Database(p); d.initialize()
d.save_cycle('boot', [SensorReading('CH1', '2026-09-30T00:00:00Z', 23.0, 109.0, '')])
assert d.health(stale_after_s=60).healthy
c = d._connect(); assert c.execute('PRAGMA foreign_keys').fetchone()[0] == 1; c.close()
try:
    d.save_cycle('boot', [SensorReading('CH1', '2026-09-30T00:00:01Z', 24.0, 110.0, '')], run_id='missing')
except sqlite3.IntegrityError:
    pass
else:
    raise AssertionError('foreign key violation accepted')
h = d.health(stale_after_s=60)
assert not h.healthy and h.error.startswith('IntegrityError') and not h.stale
class Stop:
    n = 2
    def is_set(self): return self.n <= 0
    def wait(self, timeout=None): self.n -= 1; return self.n <= 0
q = p.parent / 'sim.db'
run_acquisition(q, sensor_factory(channels=1, reads=1), Stop())
assert sqlite3.connect(q).execute('select count(*) from sampling_cycles').fetchone()[0] == 2
assert sqlite3.connect(q).execute('select count(*) from service_runs where stopped_utc is not null').fetchone()[0] == 1
print('storage, FK health/error, bounded acquisition: PASS')
PY
storage, FK health/error, bounded acquisition: PASS

$ python - <<'PY'
# Inline manual harness patched Database.save_cycle to raise OSError, then
# patched start_run and stop_run separately; it asserted logged failure wording
# and sensor closure in both lifecycle failure cases.
PY
failed to save acquisition cycle; readings were not persisted
Traceback (most recent call last):
  ...
OSError: disk write simulated
save-failure logging and start/stop sensor cleanup: PASS

$ python -c 'import sys, rtd_logger.simulated; assert "lgpio" not in sys.modules and "spidev" not in sys.modules; print("simulation import isolation: PASS")'
simulation import isolation: PASS
```

Pytest remains the only unavailable check; it was not installed. The added error-path and cleanup pytest cases therefore need execution in a pytest-enabled environment.

### Final connection-close correction

The final review found that the main `save_cycle` path still used SQLite's connection context manager directly, which commits/rolls back but does not close. It now uses `Database._connection()`, the same explicit-close helper as all other operations. The post-correction verification was:

```text
$ python -m compileall -q rtd_logger tests && python - <<'PY'
import pathlib, sqlite3, tempfile
from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database
p = pathlib.Path(tempfile.mkdtemp()) / 'save.db'
db = Database(p)
db.initialize()
cycle = db.save_cycle('boot', [SensorReading('CH1', '2026-09-30T00:00:00Z', 22.0, 108.0, '')])
assert db.health(stale_after_s=60).healthy
try:
    db.save_cycle('boot', [SensorReading('CH1', '2026-09-30T00:00:01Z', 23.0, 109.0, '')], run_id='absent')
except sqlite3.IntegrityError:
    pass
else:
    raise AssertionError('expected FK error')
health = db.health(stale_after_s=60)
assert health.error.startswith('IntegrityError') and not health.healthy
assert sqlite3.connect(p).execute('select count(*) from sampling_cycles').fetchone()[0] == 1
print('compile, save/close, rollback and writable error-health: PASS')
PY
compile, save/close, rollback and writable error-health: PASS
```

### Partial sensor factory verification

After changing sensor creation to append incrementally, compile and a manual generator-failure check passed:

```text
$ python -m compileall -q rtd_logger tests && python - <<'PY'
import pathlib, tempfile
from rtd_logger.acquisition import run_acquisition
class Sensor:
    name = 'CH1'
    closed = False
    def close(self): self.closed = True
sensor = Sensor()
def partial_factory():
    yield sensor
    raise RuntimeError('factory failed after first sensor')
class Stop:
    def is_set(self): return False
    def wait(self, timeout=None): return True
try:
    run_acquisition(pathlib.Path(tempfile.mkdtemp()) / 'partial.db', partial_factory, Stop())
except RuntimeError as exc:
    assert 'factory failed' in str(exc)
else:
    raise AssertionError('factory failure did not propagate')
assert sensor.closed
print('compile and partial factory sensor cleanup: PASS')
PY
compile and partial factory sensor cleanup: PASS
```
