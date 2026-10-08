import json
from datetime import datetime, timedelta, timezone
import sqlite3
import pytest

from rtd_logger.retention import storage_status, preview_delete, delete_logs
from rtd_logger.history import _stamp


def test_storage_thresholds_and_growth_readiness(db_with_samples, monkeypatch):
    class Stat:
        f_bavail = 9
        f_frsize = 1
        f_blocks = 100
    monkeypatch.setattr("rtd_logger.retention.os.statvfs", lambda _: Stat())
    first = storage_status(db_with_samples)
    assert first["alert"] == "critical"
    assert first["remaining_days_estimate"] is None
    class Stat:
        f_bavail = 15
        f_frsize = 1
        f_blocks = 100
    monkeypatch.setattr("rtd_logger.retention.os.statvfs", lambda _: Stat())
    assert storage_status(db_with_samples)["alert"] == "warning"
    class Stat:
        f_bavail = 30
        f_frsize = 1
        f_blocks = 100
    monkeypatch.setattr("rtd_logger.retention.os.statvfs", lambda _: Stat())
    assert storage_status(db_with_samples)["alert"] is None
    with db_with_samples._connection() as conn:
        now = datetime.now(timezone.utc)
        conn.execute("INSERT INTO storage_observations VALUES (?,?,?)",
                     (_stamp(now-timedelta(hours=30)),100,1000))
        conn.execute("INSERT INTO storage_observations VALUES (?,?,?)",
                     (_stamp(now-timedelta(hours=15)),200,900))
        conn.execute("UPDATE storage_health SET error='simulated write failure' WHERE singleton=1")
    status = storage_status(db_with_samples)
    assert status["remaining_days_estimate"] is not None
    assert not status["logging_healthy"]


def test_storage_alert_transitions_are_persisted_once_per_change(db_with_samples, monkeypatch):
    class Stat:
        f_bavail=15; f_frsize=1; f_blocks=100
    monkeypatch.setattr("rtd_logger.retention.os.statvfs",lambda _:Stat())
    storage_status(db_with_samples);storage_status(db_with_samples)
    class Stat:
        f_bavail=8; f_frsize=1; f_blocks=100
    monkeypatch.setattr("rtd_logger.retention.os.statvfs",lambda _:Stat())
    storage_status(db_with_samples)
    with db_with_samples._connection() as conn:
        transitions=conn.execute("SELECT details_json FROM events WHERE event_type='storage_alert_transition' ORDER BY event_id").fetchall()
        assert len(transitions)==2


def test_preview_requires_confirmation_revalidates_and_batches(db_with_samples):
    db_with_samples.save_cycle("boot-1", [])  # an unrelated empty cycle must survive touched-cycle cleanup
    with db_with_samples._connection() as conn:
        conn.execute("INSERT INTO calibration_captures VALUES ('cap','2026-09-30T00:00:00Z','[]','{}')")
        conn.execute("INSERT INTO calibration_profiles VALUES ('profile','2026-09-30T00:00:00Z','{}','{}',0.5,'[]','{}')")
    preview = preview_delete(db_with_samples, None)
    with pytest.raises(ValueError, match="type DELETE"):
        delete_logs(db_with_samples, preview["preview_token"], "delete")
    progress = []
    result = delete_logs(db_with_samples, preview["preview_token"], "DELETE", batch_size=2,
                         batch_callback=lambda done,total: progress.append((done,total)))
    assert result["complete"] and result["deleted_rows"] == 6
    assert progress == [(2,6),(4,6),(6,6)]
    with db_with_samples._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calibration_captures").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM calibration_profiles").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM events WHERE event_type='history_deleted'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sampling_cycles").fetchone()[0] == 1


def test_preview_expiry_and_revalidation(db_with_samples):
    with pytest.raises(ValueError, match="explicitly timezone-aware UTC"):
        preview_delete(db_with_samples, "2026-09-30T08:00:00")
    preview = preview_delete(db_with_samples, None)
    with db_with_samples._connection() as conn:
        conn.execute("UPDATE deletion_previews SET expires_utc=? WHERE token=?",
                     (_stamp(datetime.now(timezone.utc)-timedelta(seconds=1)),preview["preview_token"]))
    with pytest.raises(ValueError, match="expired"):
        delete_logs(db_with_samples, preview["preview_token"], "DELETE")
    preview = preview_delete(db_with_samples, None)
    from rtd_logger.sensor import SensorReading
    db_with_samples.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T01:02:00Z", 25.0, 110.0, "")])
    result = delete_logs(db_with_samples, preview["preview_token"], "DELETE")
    assert result["deleted_rows"] == 6
    assert db_with_samples._connect().execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 1
    preview = preview_delete(db_with_samples, None)
    with db_with_samples._connection() as conn:
        conn.execute("DELETE FROM readings WHERE sample_id=(SELECT MIN(sample_id) FROM readings)")
    with pytest.raises(ValueError, match="changed since preview"):
        delete_logs(db_with_samples, preview["preview_token"], "DELETE")


def test_active_experiment_and_export_lease_protection(db_with_samples):
    db_with_samples.start_experiment("active", "start-1")
    from rtd_logger.sensor import SensorReading
    db_with_samples.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T01:01:00Z", 20.0, 108.0, "")])
    preview = preview_delete(db_with_samples, None)
    with pytest.raises(ValueError, match="active experiment"):
        delete_logs(db_with_samples, preview["preview_token"], "DELETE")


def test_export_lease_blocks_deletion(db_with_samples):
    from rtd_logger.exports import export_csv
    stream = export_csv(db_with_samples, "2026-09-30T08:00:00", "2026-09-30T08:01:00")
    next(stream)
    preview = preview_delete(db_with_samples, None)
    with pytest.raises(ValueError, match="active export"):
        delete_logs(db_with_samples, preview["preview_token"], "DELETE")
    stream.close()


def test_failed_batch_callback_audits_partial_work_and_releases_lease(db_with_samples):
    preview=preview_delete(db_with_samples,None)
    def fail_after_first_batch(done,total):
        raise RuntimeError("progress consumer failed")
    with pytest.raises(RuntimeError,match="progress consumer"):
        delete_logs(db_with_samples,preview["preview_token"],"DELETE",batch_size=2,batch_callback=fail_after_first_batch)
    with db_with_samples._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_leases").fetchone()[0]==0
        audit=conn.execute("SELECT details_json FROM events WHERE event_type='history_deletion_failed'").fetchone()
        assert json.loads(audit[0])["deleted_rows"] == 2
    from rtd_logger.exports import export_csv
    stream=export_csv(db_with_samples,"2026-09-30T08:00:00","2026-09-30T08:01:00")
    assert next(stream).startswith("timestamp_utc,")
    stream.close()


def test_failed_final_audit_still_records_failure_and_releases_lease(db_with_samples):
    preview=preview_delete(db_with_samples,None)
    with db_with_samples._connection() as conn:
        conn.execute("""CREATE TRIGGER reject_success_audit BEFORE INSERT ON events
            WHEN NEW.event_type='history_deleted' BEGIN SELECT RAISE(ABORT,'final audit fault'); END""")
    with pytest.raises(sqlite3.IntegrityError,match="final audit fault"):
        delete_logs(db_with_samples,preview["preview_token"],"DELETE",batch_size=2)
    with db_with_samples._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_leases").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE event_type='history_deletion_failed'").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]==0


def test_partial_deletion_preserves_experiment_sample_boundaries(tmp_path):
    from rtd_logger.sensor import SensorReading
    from rtd_logger.storage import Database
    db=Database(tmp_path/"markers.db");db.initialize()
    db.save_cycle("boot",[SensorReading("CH1","2026-09-30T01:00:00Z",20.0,108.0,"")])
    experiment_id=db.start_experiment("exp","start")
    db.save_cycle("boot",[SensorReading("CH1","2026-09-30T01:00:01Z",21.0,109.0,"")])
    db.save_cycle("boot",[SensorReading("CH1","2026-09-30T01:00:02Z",22.0,110.0,"")])
    db.stop_experiment("stop")
    db.save_cycle("boot",[SensorReading("CH1","2026-09-30T01:00:03Z",23.0,111.0,"")])
    preview=preview_delete(db,"2026-09-30T01:00:02Z")
    result=delete_logs(db,preview["preview_token"],"DELETE")
    assert result["deleted_rows"]==2
    with db._connection() as conn:
        exp=conn.execute("SELECT start_sample_id,start_boundary_sample_id,end_sample_id,end_boundary_sample_id FROM experiments WHERE experiment_id=?",(experiment_id,)).fetchone()
        assert exp[0] is None and exp[1] is not None and exp[2] is not None and exp[2]==exp[3]
    history=__import__("rtd_logger.history",fromlist=["query_history"]).query_history(db,"2026-09-30T08:00:02","2026-09-30T08:00:04",["CH1"],"original",10)
    assert history["rows"][0]["experiment_id"]==experiment_id
