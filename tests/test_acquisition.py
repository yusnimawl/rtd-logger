import sqlite3
import subprocess
import sys
import fcntl

import pytest

from rtd_logger.acquisition import AcquisitionAlreadyRunning, run_acquisition
from rtd_logger.simulated import sensor_factory


class StopAfterWaits:
    def __init__(self, waits):
        self.waits_left = waits
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, timeout=None):
        self.waits_left -= 1
        if self.waits_left <= 0:
            self.stopped = True
        return self.stopped


def test_simulated_acquisition_saves_bounded_deterministic_reads(tmp_path):
    path = tmp_path / "sim.sqlite"
    run_acquisition(path, sensor_factory(channels=2, reads=2, start_c=20, step_c=1), StopAfterWaits(3))
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT channel,temperature_raw_c,resistance_ohm,fault FROM readings ORDER BY sample_id").fetchall()
        cycles = conn.execute("SELECT count(*) FROM sampling_cycles").fetchone()[0]
        runs = conn.execute("SELECT count(*) FROM service_runs WHERE stopped_utc IS NOT NULL").fetchone()[0]
    assert cycles == 3
    assert runs == 1
    assert [r[0] for r in rows] == ["CH1", "CH2"] * 3
    assert rows[0][1] < rows[2][1]
    assert rows[4][1:3] == (None, None)
    assert rows[4][3] == "SIMULATION COMPLETE"


def test_simulation_import_does_not_load_hardware_libraries():
    code = "import sys; import rtd_logger.simulated; assert 'lgpio' not in sys.modules; assert 'spidev' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_process_lock_rejects_second_acquisition_owner(tmp_path):
    path = tmp_path / "locked.sqlite"
    lock = open(f"{path}.acquisition.lock", "a+")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(AcquisitionAlreadyRunning):
            run_acquisition(path, sensor_factory(channels=0), StopAfterWaits(1))
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def test_sensor_cleanup_runs_when_start_run_fails(tmp_path, monkeypatch):
    from rtd_logger.storage import Database

    class Sensor:
        name = "CH1"
        closed = False

        def close(self):
            self.closed = True

    sensor = Sensor()

    def fail_start(self, run_id, boot_id):
        raise RuntimeError("start failed")

    monkeypatch.setattr(Database, "start_run", fail_start)
    with pytest.raises(RuntimeError, match="start failed"):
        run_acquisition(tmp_path / "start-fail.sqlite", lambda: [sensor], StopAfterWaits(1))
    assert sensor.closed


def test_sensor_cleanup_runs_when_stop_run_fails(tmp_path, monkeypatch):
    from rtd_logger.storage import Database

    class Sensor:
        name = "CH1"
        closed = False

        def close(self):
            self.closed = True

    sensor = Sensor()

    def fail_stop(self, run_id):
        raise RuntimeError("stop failed")

    monkeypatch.setattr(Database, "stop_run", fail_stop)
    with pytest.raises(RuntimeError, match="stop failed"):
        run_acquisition(tmp_path / "stop-fail.sqlite", lambda: [sensor], StopAfterWaits(0))
    assert sensor.closed


def test_acquisition_persists_ic_status_and_preserves_measurement(tmp_path):
    import sqlite3

    class Sensor:
        name = "T01"

        def read(self):
            return 22.5, 108.7, ""

        def check_ic(self):
            return "IC OK"

    path = tmp_path / "ic-status.sqlite"
    run_acquisition(path, lambda: [Sensor()], StopAfterWaits(1))
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT temperature_raw_c,resistance_ohm,ic_status FROM readings").fetchone()
    assert row == (22.5, 108.7, "IC OK")


def test_acquisition_checks_ic_even_when_measurement_raises(tmp_path):
    import sqlite3

    class Sensor:
        name = "T01"

        def read(self):
            raise OSError("RTD transaction failed")

        def check_ic(self):
            return "IC OK"

    path = tmp_path / "ic-after-read-error.sqlite"
    run_acquisition(path, lambda: [Sensor()], StopAfterWaits(1))
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT fault,ic_status FROM readings").fetchone()
    assert row == ("READ ERROR: OSError: RTD transaction failed", "IC OK")


def test_partial_sensor_factory_results_are_closed_when_generator_raises(tmp_path):
    class Sensor:
        name = "CH1"
        closed = False

        def close(self):
            self.closed = True

    sensor = Sensor()

    def partial_factory():
        yield sensor
        raise RuntimeError("factory failed after first sensor")

    with pytest.raises(RuntimeError, match="factory failed"):
        run_acquisition(tmp_path / "factory-fail.sqlite", partial_factory, StopAfterWaits(1))
    assert sensor.closed
