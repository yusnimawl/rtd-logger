import json
import sqlite3

import pytest

from rtd_logger.commands import CommandKind, CommandState, validate_command
from rtd_logger.acquisition import run_acquisition
from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


def test_command_ack_idempotency_and_duplicate_ids(tmp_path):
    path = tmp_path / "commands.db"
    db = Database(path)
    db.initialize()
    assert db.enqueue_command(CommandKind.START_EXPERIMENT, {"name": "  test  "}, "cmd-1") == "cmd-1"
    db.enqueue_command("start_experiment", {"name": "test"}, "cmd-1")
    assert len(db.process_commands()) == 1
    assert db.process_commands() == []
    command = db.get_command("cmd-1")
    assert command.kind is CommandKind.START_EXPERIMENT
    assert command.state is CommandState.SUCCEEDED
    assert command.payload == {"name": "test"}
    with pytest.raises(ValueError):
        db.enqueue_command("stop_experiment", {}, "cmd-1")
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT state,result_json FROM commands WHERE command_id='cmd-1'").fetchone()
    assert row[0] == CommandState.SUCCEEDED.value
    assert json.loads(row[1])["experiment_id"]
    conn.close()


def test_direct_idempotency_checks_full_action_and_queue_global_ids(tmp_path):
    db = Database(tmp_path / "direct-ids.db")
    db.initialize()
    first = db.start_experiment("bath", "one-id")
    assert db.start_experiment("bath", "one-id") == first
    with pytest.raises(ValueError):
        db.start_experiment("other bath", "one-id")
    with pytest.raises(ValueError):
        db.stop_experiment("one-id")
    db.stop_experiment("two-id")
    with pytest.raises(ValueError):
        db.enqueue_command("start_experiment", {"name": "bath"}, "two-id")


def test_queued_stop_acknowledges_and_closes_experiment(tmp_path):
    path = tmp_path / "queued-stop.db"
    db = Database(path)
    db.initialize()
    db.enqueue_command("start_experiment", {"name": "bath"}, "start")
    db.process_commands()
    db.enqueue_command("stop_experiment", {}, "stop")
    assert len(db.process_commands()) == 1
    assert db.get_command("stop").state is CommandState.SUCCEEDED
    assert sqlite3.connect(path).execute("SELECT status FROM experiments").fetchone()[0] == "completed"


def test_invalid_and_expired_commands(tmp_path):
    path = tmp_path / "expiry.db"
    db = Database(path)
    db.initialize()
    with pytest.raises(ValueError):
        validate_command("start_experiment", {"name": " "})
    with pytest.raises(ValueError):
        db.enqueue_command("unknown", {}, "bad-kind")
    db.enqueue_command("stop_experiment", {}, "stale")
    db.start_run("run-1", "boot-1")
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT state,error FROM commands WHERE command_id='stale'").fetchone() == (
        "expired", "acquisition service restarted")
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event_type='command_expired'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event_type='service_run_started'").fetchone()[0] == 1
    conn.close()


def test_new_os_boot_recovers_but_same_boot_run_restart_keeps_marker(tmp_path):
    path = tmp_path / "boots.db"
    db = Database(path)
    db.initialize()
    db.start_run("run-1", "old-boot")
    db.stop_run("run-1")
    db.start_run("run-2", "current-boot")
    db.start_experiment("bath", "start-1")
    db.stop_run("run-2")
    assert sqlite3.connect(path).execute("SELECT status FROM experiments").fetchone()[0] == "active"
    # Wall clock ordering can disagree with durable insertion order after a
    # clock correction. The latest inserted run has current-boot, so run-3
    # must preserve the marker even though run-1's timestamp now sorts last.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE service_runs SET started_utc='2099-01-01T00:00:00Z' WHERE run_id='run-1'")
    db.start_run("run-3", "current-boot")
    assert sqlite3.connect(path).execute("SELECT status FROM experiments").fetchone()[0] == "active"
    db.start_run("run-4", "new-boot")
    assert sqlite3.connect(path).execute("SELECT status FROM experiments").fetchone()[0] == "interrupted"


def test_recovery_without_saved_sample_does_not_invent_timestamp(tmp_path):
    path = tmp_path / "no-sample.db"
    db = Database(path)
    db.initialize()
    db.save_cycle("boot-1", [SensorReading("CH1", "2026-09-30T00:00:05Z", 20.0, 107.8, "")])
    db.start_run("run-1", "boot-1")
    db.start_experiment("early", "start-1")
    db.start_run("run-2", "boot-2")
    row = sqlite3.connect(path).execute(
        "SELECT status,ended_utc,end_sample_id,end_time_label FROM experiments").fetchone()
    assert row == ("interrupted", None, None, "last known sample unavailable")


def test_acquisition_keeps_saving_after_new_boot_recovery(tmp_path, monkeypatch):
    path = tmp_path / "recover-acquisition.db"
    db = Database(path)
    db.initialize()
    db.start_run("old-run", "old-boot")
    db.start_experiment("open", "start-open")
    db.stop_run("old-run")
    monkeypatch.setattr("rtd_logger.acquisition._boot_id", lambda: "new-boot")

    class StopAfterTwo:
        def __init__(self): self.waits = 0
        def is_set(self): return False
        def wait(self, timeout=None):
            self.waits += 1
            return self.waits >= 2

    class Sensor:
        name = "CH1"
        def read(self): return 20.0, 107.8, ""
        def close(self): pass

    run_acquisition(path, lambda: [Sensor()], StopAfterTwo(), interval_s=0)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2
    assert conn.execute("SELECT status,ended_utc FROM experiments").fetchone() == ("interrupted", None)
    conn.close()


def test_task3_migration_adds_sample_boundary_and_reserves_direct_ids(tmp_path):
    path = tmp_path / "early-task3.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE service_runs(run_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL, started_utc TEXT NOT NULL, stopped_utc TEXT);
        CREATE TABLE sampling_cycles(cycle_id INTEGER PRIMARY KEY AUTOINCREMENT, boot_id TEXT NOT NULL, run_id TEXT, timestamp_utc TEXT NOT NULL);
        CREATE TABLE readings(sample_id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id INTEGER NOT NULL, channel TEXT NOT NULL, timestamp_utc TEXT NOT NULL, temperature_raw_c REAL, resistance_ohm REAL, fault TEXT NOT NULL);
        CREATE TABLE experiments(experiment_id TEXT PRIMARY KEY, name TEXT NOT NULL, started_utc TEXT NOT NULL, ended_utc TEXT, status TEXT NOT NULL, calibration_profile_id TEXT, start_command_id TEXT NOT NULL UNIQUE, stop_command_id TEXT UNIQUE, end_sample_id INTEGER, end_time_label TEXT);
        INSERT INTO service_runs VALUES ('old-run','old-boot','2026-01-01T00:00:00Z',NULL);
        INSERT INTO sampling_cycles VALUES (1,'old-boot','old-run','2026-01-01T00:00:01Z');
        INSERT INTO readings VALUES (1,1,'CH1','2026-01-01T00:00:01Z',20.0,107.8,'');
        INSERT INTO experiments VALUES ('exp','legacy','2026-01-01T00:00:02Z',NULL,'active',NULL,'legacy-start',NULL,NULL,NULL);
    """)
    conn.close()
    db = Database(path)
    db.initialize()
    db.initialize()
    conn = sqlite3.connect(path)
    assert "start_sample_id" in {row[1] for row in conn.execute("PRAGMA table_info(experiments)")}
    assert conn.execute("SELECT start_sample_id FROM experiments").fetchone()[0] == 1
    conn.close()
    db.start_run("new-run", "new-boot")
    assert db.get_command("legacy-start").state is CommandState.SUCCEEDED
    assert sqlite3.connect(path).execute("SELECT ended_utc FROM experiments").fetchone()[0] is None
