import sqlite3

import pytest

from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


def test_markers_do_not_pause_sampling_and_events(tmp_path):
    path = tmp_path / "markers.db"
    db = Database(path)
    db.initialize()
    db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:00Z", 20.0, 107.8, "")])
    eid = db.start_experiment("bath run", "start-1")
    db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:01Z", 21.0, 108.2, "")])
    assert db.stop_experiment("stop-1") == eid
    db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:02Z", 22.0, 108.6, "")])
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 3
    assert conn.execute("SELECT status,calibration_profile_id FROM experiments").fetchone() == ("completed", None)
    assert [r[0] for r in conn.execute("SELECT event_type FROM events WHERE event_type LIKE 'experiment_%'")] == [
        "experiment_started", "experiment_stopped"]
    conn.close()


def test_recovery_uses_last_sample_and_only_one_active(tmp_path):
    path = tmp_path / "recovery.db"
    db = Database(path)
    db.initialize()
    before_id = db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:05Z", 20.0, 107.8, "")])
    eid = db.start_experiment("interrupted", "start-1")
    sample_id = db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:06Z", 21.0, 108.2, "")])
    assert sample_id > before_id
    with pytest.raises(ValueError):
        db.start_experiment("second", "start-2")
    assert db.recover_open_experiment(sample_id) == eid
    assert db.recover_open_experiment(sample_id) is None
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT status,ended_utc,end_sample_id,end_time_label FROM experiments").fetchone() == (
        "interrupted", "2026-09-30T00:00:06.000000Z", sample_id, "last known sample")
    assert conn.execute("SELECT event_type FROM events ORDER BY event_id").fetchall()[-1] == ("experiment_interrupted",)
    conn.close()


def test_pre_start_sample_is_never_used_as_recovery_time(tmp_path):
    path = tmp_path / "pre-start-only.db"
    db = Database(path)
    db.initialize()
    pre_start = db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:05Z", 20.0, 107.8, "")])
    db.start_run("run-1", "boot-1")
    db.start_experiment("early", "start-1")
    db.stop_run("run-1")
    db.start_run("run-2", "boot-2")
    row = sqlite3.connect(path).execute(
        "SELECT status,ended_utc,end_sample_id,end_time_label FROM experiments").fetchone()
    assert row == ("interrupted", None, None, "last known sample unavailable")
    assert pre_start is not None


def test_recovery_uses_durable_start_boundary_when_fk_was_cleared(tmp_path):
    path=tmp_path/"durable-boundary.db"
    db=Database(path);db.initialize()
    pre_start=db.save_cycle("boot-1",[SensorReading("CH1","2026-09-30T00:00:05Z",20.0,107.8,"")])
    db.start_experiment("early","start-1")
    with db._connection() as conn:
        conn.execute("UPDATE experiments SET start_sample_id=NULL")
    db.recover_open_experiment(pre_start)
    row=sqlite3.connect(path).execute("SELECT status,ended_utc,end_sample_id,end_time_label FROM experiments").fetchone()
    assert row==("interrupted",None,None,"last known sample unavailable")
