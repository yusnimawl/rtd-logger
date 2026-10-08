"""Cross-feature regression through public acquisition and database APIs.

This test uses an in-process fake sensor and temporary SQLite storage. It never
opens GPIO/SPI devices and does not import the Dash application.
"""
from datetime import datetime, timedelta, timezone
import csv
import io
import sqlite3

import pytest

from rtd_logger.acquisition import run_acquisition
from rtd_logger.commands import CommandState
from rtd_logger.exports import export_csv
from rtd_logger.history import query_history
from rtd_logger.retention import storage_status
from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


class StopAfterOneCycle:
    def __init__(self):
        self.waited = False

    def is_set(self):
        return self.waited

    def wait(self, _timeout=None):
        self.waited = True
        return True


class FakeSensor:
    name = "CH1"

    def __init__(self, on_read=None):
        self.on_read = on_read

    def read(self):
        if self.on_read:
            self.on_read()
        return 19.0, 107.4, ""


def _queue_command_on_read(db, kind, payload, command_id):
    """Queue after acquisition startup, immediately before its cycle commit."""
    def enqueue():
        db.enqueue_command(kind, payload, command_id)

    return lambda: [FakeSensor(enqueue)]


def _save_temperature(db, temperature):
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.save_cycle("integration-boot", [SensorReading("CH1", stamp, temperature, 100.0 + temperature, "")])


def _capture_reference(db, temperature, reference, role):
    _save_temperature(db, temperature)
    capture = db.capture_latest(["CH1"], max_age_s=5)
    return db.add_calibration_reference(capture.capture_id, "CH1", reference, role=role)


def test_end_to_end_simulated_logging_calibration_history_recovery_and_storage(tmp_path, monkeypatch):
    path = tmp_path / "integration.sqlite3"
    db = Database(path)

    # The actual acquisition loop writes one simulated cycle and closes cleanly.
    run_acquisition(path, lambda: [FakeSensor()], StopAfterOneCycle())
    with db._connection() as conn:
        run = conn.execute("SELECT boot_id,stopped_utc FROM service_runs").fetchone()
        cycle_count = conn.execute("SELECT COUNT(*) FROM sampling_cycles").fetchone()[0]
        saved = conn.execute("SELECT channel,temperature_raw_c,fault FROM readings").fetchone()
    assert run[0] and run[1]
    assert cycle_count == 1
    assert tuple(saved) == ("CH1", 19.0, "")
    assert db.health(stale_after_s=60).healthy

    # Save frozen captures at distinct temperatures, then build a profile from
    # fit evidence and a separate independent validation capture.
    fit_ids = [_capture_reference(db, temp, temp + 0.25, "fit") for temp in (10.0, 20.0, 30.0)]
    validation_id = _capture_reference(db, 25.0, 25.25, "validation")
    profile_id = db.create_calibration_profile(
        fit_ids,
        [validation_id],
        reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
        channel_metadata={"CH1": {
            "channel_identity": "CH1", "probe_identity": "simulated probe",
            "module_configuration": "simulated MAX31865", "wiring_configuration": "3-wire PT100",
        }},
        acceptance_threshold_c=0.5,
    )
    profile = db.get_calibration_profile(profile_id)
    assert profile["channels"][0]["validation_pass_count"] == 1
    activation_id = "integration-activate"
    run_acquisition(path, _queue_command_on_read(
        db, "activate_calibration", {"profile_id": profile_id}, activation_id), StopAfterOneCycle())
    assert db.get_command(activation_id).state is CommandState.SUCCEEDED
    assert db.get_command(activation_id).result["channels"] == ["CH1"]
    _save_temperature(db, 40.0)
    with db._connection() as conn:
        calibrated = conn.execute(
            "SELECT temperature_raw_c,temperature_corrected_c,calibration_profile_id,calibration_extrapolated "
            "FROM readings ORDER BY sample_id DESC LIMIT 1"
        ).fetchone()
    assert calibrated[0] == 40.0
    assert calibrated[1] == pytest.approx(40.25)
    assert tuple(calibrated[2:]) == (profile_id, 1)

    start_id = "integration-start"
    run_acquisition(path, _queue_command_on_read(
        db, "start_experiment", {"name": "integration run"}, start_id), StopAfterOneCycle())
    assert db.get_command(start_id).state is CommandState.SUCCEEDED
    experiment_id = db.get_command(start_id).result["experiment_id"]
    _save_temperature(db, 41.0)
    stop_id = "integration-stop"
    run_acquisition(path, _queue_command_on_read(
        db, "stop_experiment", {}, stop_id), StopAfterOneCycle())
    assert db.get_command(stop_id).state is CommandState.SUCCEEDED
    assert db.get_command(stop_id).result["experiment_id"] == experiment_id
    _save_temperature(db, 42.0)

    start = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    end = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    history = query_history(db, start, end, ["CH1"], "both", 100)
    marked = [row for row in history["rows"] if row["experiment_id"] == experiment_id]
    assert history["sample_count"] >= 8
    assert marked and {row["temperature_raw_c"] for row in marked} == {19.0, 41.0}

    exported = list(csv.DictReader(io.StringIO("".join(export_csv(db, start, end, ["CH1"], chunk_size=2)))))
    marked_csv = [row for row in exported if row["experiment_id"] == experiment_id]
    assert marked_csv
    assert {row["channel"] for row in marked_csv} == {"CH1"}
    assert {float(row["temp_raw_c"]) for row in marked_csv} == {19.0, 41.0}
    assert exported[0]["calibration_id"] == ""
    assert any(row["calibration_id"] == profile_id for row in exported)

    # A simulated new boot through the acquisition service recovers an open
    # experiment using its last durable sample.
    interrupted_id = db.start_experiment("interrupted run", "restart-start")
    _save_temperature(db, 43.0)
    monkeypatch.setattr("rtd_logger.acquisition._boot_id", lambda: "different-simulated-boot")
    run_acquisition(path, lambda: [FakeSensor()], StopAfterOneCycle())
    with db._connection() as conn:
        interrupted = conn.execute(
            "SELECT status,end_time_label FROM experiments WHERE experiment_id=?", (interrupted_id,)
        ).fetchone()
    assert tuple(interrupted) == ("interrupted", "last known sample")

    # A duplicate channel makes the cycle transaction fail and persists a
    # visible storage error consumed by the storage status API.
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    with pytest.raises(sqlite3.IntegrityError):
        db.save_cycle("integration-boot", [
            SensorReading("CH1", stamp, 44.0, 144.0, ""),
            SensorReading("CH1", stamp, 45.0, 145.0, ""),
        ])
    status = storage_status(db)
    assert status["alert_transition_persisted"]
    assert status["logging_healthy"] is False
    assert "IntegrityError" in status["logging_error"]
