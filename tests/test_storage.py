from datetime import datetime
import sqlite3
from pathlib import Path

import pytest

from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


def test_ic_status_defaults_and_persists_and_migrates_old_schema(tmp_path):
    path = tmp_path / "old.sqlite"
    db = Database(path)
    db.initialize()
    db.save_cycle("boot", [SensorReading("T01", "2026-09-30T10:00:00Z", None, None, "NOT FOUND")])
    db.save_cycle("boot", [SensorReading("T02", "2026-09-30T10:00:01Z", 25.0, 109.7, "", "IC OK")])
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT channel,ic_status FROM readings ORDER BY sample_id").fetchall()
        conn.execute("ALTER TABLE readings RENAME COLUMN ic_status TO legacy_ic_status")
        conn.execute("ALTER TABLE readings DROP COLUMN legacy_ic_status")
    db.initialize()
    with sqlite3.connect(path) as conn:
        migrated = conn.execute("SELECT ic_status FROM readings").fetchall()
    assert rows == [("T01", "UNKNOWN"), ("T02", "IC OK")]
    assert migrated == [("UNKNOWN",), ("UNKNOWN",)]


def test_invalid_ic_status_rejected(tmp_path):
    db = Database(tmp_path / "invalid-status.sqlite")
    db.initialize()
    with pytest.raises(ValueError, match="invalid IC status"):
        db.save_cycle("boot", [SensorReading("T01", "2026-09-30T10:00:00Z", None, None, "", "HEALTHY")])
from rtd_logger.storage import Database


def test_schema_settings_relationships_and_persistence(tmp_path):
    path = tmp_path / "measurements.sqlite"
    db = Database(path)
    db.initialize()
    db.start_run("run-1", "boot-1")
    reading = SensorReading("CH1", "2026-09-30T10:00:00Z", 24.9, 109.7, "")
    cycle_id = db.save_cycle("boot-1", [reading], run_id="run-1")
    settings = db._connect()
    try:
        assert settings.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert settings.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        settings.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        cycle = conn.execute("SELECT boot_id,run_id,timestamp_utc FROM sampling_cycles WHERE cycle_id=?",
                             (cycle_id,)).fetchone()
        sample = conn.execute("SELECT channel,timestamp_utc,temperature_raw_c,resistance_ohm,fault,cycle_id FROM readings").fetchone()
    assert cycle[:2] == ("boot-1", "run-1")
    assert datetime.fromisoformat(cycle[2].replace("Z", "+00:00")).utcoffset().total_seconds() == 0
    assert sample == ("CH1", "2026-09-30T10:00:00.000000Z", 24.9, 109.7, "", cycle_id)
    assert Database(path).health().last_cycle_id == cycle_id


def test_fault_rows_allow_missing_measurements(tmp_path):
    db = Database(tmp_path / "fault.sqlite")
    db.initialize()
    db.save_cycle("boot", [SensorReading("CH2", "2026-09-30T10:00:00+00:00", None, None, "NOT FOUND")])
    with sqlite3.connect(db.path) as conn:
        assert conn.execute("SELECT temperature_raw_c,resistance_ohm,fault FROM readings").fetchone() == (None, None, "NOT FOUND")


def test_non_utc_or_naive_timestamp_is_rejected_atomically(tmp_path):
    db = Database(tmp_path / "invalid.sqlite")
    db.initialize()
    with pytest.raises(ValueError, match="timestamp must be UTC"):
        db.save_cycle("boot", [SensorReading("CH1", "2026-09-30T10:00:00", 1.0, 100.0, "")])
    with sqlite3.connect(db.path) as conn:
        assert conn.execute("SELECT count(*) FROM sampling_cycles").fetchone()[0] == 0
        assert conn.execute("SELECT error FROM storage_health").fetchone()[0].startswith("ValueError")


def test_database_write_error_is_visible(tmp_path):
    directory = tmp_path / "is-a-directory"
    directory.mkdir()
    db = Database(directory)
    with pytest.raises(sqlite3.OperationalError):
        db.initialize()


def test_foreign_keys_reject_invalid_cycle_run_relationship(tmp_path):
    db = Database(tmp_path / "foreign-key.sqlite")
    db.initialize()
    conn = db._connect()
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        db.save_cycle("boot", [SensorReading("CH1", "2026-09-30T10:00:00Z", 1.0, 100.0, "")],
                      run_id="missing-run")
    health = db.health()
    assert not health.healthy
    assert not health.stale
    assert health.error.startswith("IntegrityError")
    with sqlite3.connect(db.path) as conn:
        assert conn.execute("SELECT count(*) FROM sampling_cycles").fetchone()[0] == 0


def test_failed_write_records_error_when_database_remains_writable(tmp_path):
    db = Database(tmp_path / "failure-health.sqlite")
    db.initialize()
    with pytest.raises(sqlite3.IntegrityError):
        db.save_cycle("boot", [
            SensorReading("CH1", "2026-09-30T10:00:00Z", 1.0, 100.0, ""),
            SensorReading("CH1", "2026-09-30T10:00:01Z", 2.0, 101.0, ""),
        ])
    health = db.health()
    assert not health.healthy
    assert health.error.startswith("IntegrityError")
    assert health.last_cycle_id is None


def test_health_reports_missing_or_old_heartbeat_as_stale(tmp_path):
    db = Database(tmp_path / "stale.sqlite")
    db.initialize()
    assert db.health().stale
    db.save_cycle("boot", [SensorReading("CH1", "2026-09-30T10:00:00Z", 1.0, 100.0, "")])
    assert not db.health(stale_after_s=60).stale
    assert db.health(stale_after_s=-1).stale
