"""Storage reporting and explicitly confirmed, batched measurement deletion."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import secrets
import sqlite3
import uuid

from .history import _stamp, explicit_utc, to_utc

WARNING_FREE_PERCENT = 20.0
CRITICAL_FREE_PERCENT = 10.0
PREVIEW_TTL = timedelta(minutes=10)


def _utcnow():
    return datetime.now(timezone.utc)


def _file_bytes(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def storage_status(db, *, estimate_window_hours=24, minimum_observations=3):
    """Report filesystem free space, DB/WAL usage, oldest row and cautious growth estimate."""
    path = os.path.abspath(db.path)
    stat = os.statvfs(os.path.dirname(path) or ".")
    free = stat.f_bavail * stat.f_frsize
    total = stat.f_blocks * stat.f_frsize
    percent = (100.0 * free / total) if total else 0.0
    db_bytes, wal_bytes = _file_bytes(path), _file_bytes(path + "-wal")
    alert = "critical" if percent < CRITICAL_FREE_PERCENT else "warning" if percent < WARNING_FREE_PERCENT else None
    transition_persisted = False
    try:
        with db._connection() as conn:
            oldest = conn.execute("SELECT MIN(timestamp_utc) FROM readings").fetchone()[0]
            health = dict(conn.execute("SELECT heartbeat_utc,error FROM storage_health WHERE singleton=1").fetchone())
            conn.execute("""CREATE TABLE IF NOT EXISTS storage_observations
                (observed_utc TEXT PRIMARY KEY, used_bytes INTEGER NOT NULL, free_bytes INTEGER NOT NULL)""")
            now = _utcnow()
            conn.execute("INSERT INTO storage_observations VALUES (?,?,?)", (_stamp(now), db_bytes+wal_bytes, free))
            conn.execute("DELETE FROM storage_observations WHERE observed_utc < ?", (_stamp(now-timedelta(days=30)),))
            observations = conn.execute("SELECT observed_utc,used_bytes,free_bytes FROM storage_observations ORDER BY observed_utc").fetchall()
            conn.execute("""CREATE TABLE IF NOT EXISTS storage_alert_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), alert TEXT, changed_utc TEXT NOT NULL)""")
            prior = conn.execute("SELECT alert FROM storage_alert_state WHERE singleton=1").fetchone()
            old_alert = prior[0] if prior else None
            if prior is None or old_alert != alert:
                conn.execute("""INSERT INTO storage_alert_state VALUES (1,?,?) ON CONFLICT(singleton) DO UPDATE
                    SET alert=excluded.alert,changed_utc=excluded.changed_utc""", (alert,_stamp(now)))
                conn.execute("INSERT INTO events(event_type,occurred_utc,details_json) VALUES ('storage_alert_transition',?,?)",
                    (_stamp(now),json.dumps({"previous":old_alert,"current":alert,"free_percent":percent},separators=(",",":"))))
            transition_persisted = True
    except sqlite3.Error:
        oldest, health, observations = None, {"error": "storage query failed", "heartbeat_utc": None}, []
    estimate = None
    if len(observations) >= minimum_observations:
        first, last = observations[0], observations[-1]
        elapsed = (to_utc(last["observed_utc"])-to_utc(first["observed_utc"])).total_seconds()/3600
        growth = int(last["used_bytes"])-int(first["used_bytes"])
        if elapsed >= estimate_window_hours and growth > 0:
            rate = growth / elapsed
            estimate = max(0.0, free / (rate * 24.0))
    return {"filesystem_free_bytes": free, "filesystem_total_bytes": total, "free_percent": percent,
            "database_bytes": db_bytes, "wal_bytes": wal_bytes, "oldest_row_utc": oldest,
            "remaining_days_estimate": estimate, "estimate_uncertain": estimate is not None,
            "alert_transition_persisted": transition_persisted,
            "alert": alert, "logging_healthy": health.get("error") is None,
            "logging_error": health.get("error"), "heartbeat_utc": health.get("heartbeat_utc")}


def _cutoff(value):
    return None if value is None else _stamp(explicit_utc(value))


def _selection(conn, cutoff, max_sample_id=None):
    conditions, args = [], []
    if cutoff is not None:
        conditions.append("timestamp_utc < ?")
        args.append(cutoff)
    if max_sample_id is not None:
        conditions.append("sample_id <= ?")
        args.append(max_sample_id)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return conn.execute(f"SELECT COUNT(*),MIN(timestamp_utc),MAX(timestamp_utc) FROM readings{where}", args).fetchone()


def preview_delete(db, cutoff_utc=None):
    """Create a ten-minute opaque deletion preview. A cutoff deletes rows strictly before it."""
    cutoff = _cutoff(cutoff_utc)
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    with db._connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS deletion_previews (
            token TEXT PRIMARY KEY, cutoff_utc TEXT, row_count INTEGER NOT NULL,
            first_utc TEXT, last_utc TEXT, created_utc TEXT NOT NULL, expires_utc TEXT NOT NULL,
            max_sample_id INTEGER NOT NULL DEFAULT 0)""")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(deletion_previews)")}
        if "max_sample_id" not in columns:
            conn.execute("ALTER TABLE deletion_previews ADD COLUMN max_sample_id INTEGER NOT NULL DEFAULT 0")
        conn.execute("DELETE FROM deletion_previews WHERE expires_utc < ?", (_stamp(now),))
        max_id = conn.execute("SELECT COALESCE(MAX(sample_id),0) FROM readings").fetchone()[0]
        stats = _selection(conn, cutoff, max_id)
        conn.execute("INSERT INTO deletion_previews VALUES (?,?,?,?,?,?,?,?)",
                     (token,cutoff,stats[0],stats[1],stats[2],_stamp(now),_stamp(now+PREVIEW_TTL),max_id))
        experiments = conn.execute("""SELECT DISTINCT e.experiment_id,e.name FROM experiments e
            JOIN readings r ON r.sample_id > COALESCE(e.start_boundary_sample_id,e.start_sample_id,0) AND r.sample_id <=
            COALESCE(e.end_boundary_sample_id,e.end_sample_id,(SELECT MAX(sample_id) FROM readings))
            WHERE (? IS NULL OR r.timestamp_utc < ?) ORDER BY e.experiment_id""", (cutoff,cutoff)).fetchall()
    return {"preview_token": token, "expires_utc": _stamp(now+PREVIEW_TTL), "row_count": stats[0],
            "first_utc": stats[1], "last_utc": stats[2], "cutoff_utc": cutoff,
            "experiments": [dict(r) for r in experiments]}


def _active_intersection(conn, cutoff):
    q = """SELECT 1 FROM experiments e JOIN readings r ON r.sample_id>COALESCE(e.start_boundary_sample_id,e.start_sample_id,0)
        WHERE e.status='active' AND (? IS NULL OR r.timestamp_utc<?) LIMIT 1"""
    return conn.execute(q, (cutoff,cutoff)).fetchone() is not None


def delete_logs(db, preview_token, confirmation, *, batch_size=500, batch_callback=None):
    """Revalidate and delete rows in short transactions; calibration evidence is retained.

    ``batch_callback(deleted, total)`` can report progress. SQLite incremental vacuum
    steps and a passive WAL checkpoint are attempted after row deletion.
    """
    if confirmation != "DELETE":
        raise ValueError("type DELETE to confirm measurement deletion")
    if not isinstance(batch_size,int) or isinstance(batch_size,bool) or batch_size < 1:
        raise ValueError("batch_size must be positive")
    with db._connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS export_leases (
            lease_id TEXT PRIMARY KEY, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
            cutoff_sample_id INTEGER NOT NULL, expires_utc TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS maintenance_leases (
            lease_id TEXT PRIMARY KEY, expires_utc TEXT NOT NULL)""")
        conn.execute("DELETE FROM maintenance_leases WHERE expires_utc<=?", (_stamp(_utcnow()),))
        if conn.execute("SELECT 1 FROM maintenance_leases WHERE expires_utc>? LIMIT 1", (_stamp(_utcnow()),)).fetchone():
            raise ValueError("another historical deletion is in progress")
        preview = conn.execute("SELECT * FROM deletion_previews WHERE token=?", (preview_token,)).fetchone()
        if preview is None or to_utc(preview["expires_utc"]) <= _utcnow():
            raise ValueError("deletion preview is missing or expired")
        stats = _selection(conn, preview["cutoff_utc"], preview["max_sample_id"])
        if (stats[0],stats[1],stats[2]) != (preview["row_count"],preview["first_utc"],preview["last_utc"]):
            raise ValueError("history changed since preview; create a new preview")
        if _active_intersection(conn, preview["cutoff_utc"]):
            raise ValueError("cannot delete samples belonging to an active experiment")
        if conn.execute("""SELECT 1 FROM export_leases WHERE expires_utc>? AND start_utc<=?
            AND end_utc>? LIMIT 1""", (_stamp(_utcnow()), preview["last_utc"] or "", preview["first_utc"] or "" )).fetchone():
            raise ValueError("cannot delete samples covered by an active export")
        maintenance_id = uuid.uuid4().hex
        conn.execute("INSERT INTO maintenance_leases VALUES (?,?)",
                     (maintenance_id,_stamp(_utcnow()+timedelta(minutes=30))))
    total, progress = int(preview["row_count"]), {"deleted":0}
    try:
        _delete_batches(db,preview,total,batch_size,batch_callback,progress,maintenance_id)
        deleted=progress["deleted"]
        before = _db_reclaimable_bytes(db.path)
        # Keep the lease through physical cleanup and the completion audit so an
        # export cannot race maintenance between its final batch and checkpoint.
        with db._connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            conn.execute("PRAGMA incremental_vacuum(128)")
        after = _db_reclaimable_bytes(db.path)
        with db._connection() as conn:
            conn.execute("INSERT INTO events(event_type,occurred_utc,details_json) VALUES ('history_deleted',?,?)",
                         (_stamp(_utcnow()),json.dumps({"deleted_rows":deleted,"cutoff_utc":preview["cutoff_utc"],"row_deletion_complete":deleted==total})))
            conn.execute("DELETE FROM deletion_previews WHERE token=?", (preview_token,))
            conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?", (maintenance_id,))
        return {"deleted_rows":deleted,"total_rows":total,"complete":deleted==total,
                "reclaimed_bytes":max(0,before-after),"row_deletion_complete":deleted==total,
                "physical_reclamation_may_continue":True}
    except BaseException as exc:
        # Earlier committed batches remain deleted and are explicitly audited.
        # The maintenance lease is released even when a batch or UI callback fails.
        try:
            with db._connection() as conn:
                conn.execute("INSERT INTO events(event_type,occurred_utc,details_json) VALUES ('history_deletion_failed',?,?)",
                    (_stamp(_utcnow()),json.dumps({"deleted_rows":progress["deleted"],"total_rows":total,
                    "cutoff_utc":preview["cutoff_utc"],"error":f"{type(exc).__name__}: {exc}"})))
        except sqlite3.Error:
            pass
        try:
            with db._connection() as conn:
                conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?", (maintenance_id,))
        except sqlite3.Error:
            pass
        raise
    finally:
        _release_maintenance_lease(db,maintenance_id)


def delete_logs_batch(db, preview_token, confirmation, *, batch_size=500):
    try:
        return _delete_logs_batch_step(db, preview_token, confirmation, batch_size=batch_size)
    except Exception as exc:
        # A later guard failure can happen after earlier batches committed. The
        # job and coordination lease must be closed atomically enough to avoid
        # leaving exports blocked indefinitely, with partial progress audited.
        try:
            with db._connection() as conn:
                tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "deletion_jobs" in tables:
                    job = conn.execute("SELECT * FROM deletion_jobs WHERE preview_token=?", (preview_token,)).fetchone()
                    if job is None and "deletion_previews" in tables:
                        preview = conn.execute("SELECT * FROM deletion_previews WHERE token=?", (preview_token,)).fetchone()
                        if preview is not None:
                            conn.execute("INSERT INTO deletion_jobs VALUES (?,?,?,?,0,'failed',?)",
                                (preview_token, preview["cutoff_utc"], preview["max_sample_id"], preview["row_count"], _stamp(_utcnow())))
                            job = conn.execute("SELECT * FROM deletion_jobs WHERE preview_token=?", (preview_token,)).fetchone()
                    if job is not None and job["status"] != "complete":
                        conn.execute("UPDATE deletion_jobs SET status='failed' WHERE preview_token=?", (preview_token,))
                        if "maintenance_leases" in tables:
                            conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?", ("web-clear:" + preview_token,))
                        conn.execute("INSERT INTO events(event_type,occurred_utc,details_json) VALUES ('history_deletion_failed',?,?)",
                            (_stamp(_utcnow()), json.dumps({"deleted_rows": job["deleted_rows"], "total_rows": job["total_rows"],
                             "cutoff_utc": job["cutoff_utc"], "error": f"{type(exc).__name__}: {exc}"}, separators=(",", ":"))))
        except Exception:
            # Preserve the original failure if SQLite cannot accept the audit.
            pass
        raise


def _delete_logs_batch_step(db, preview_token, confirmation, *, batch_size=500):
    """Apply at most one bounded cleanup batch; safe to call once per sample cycle.

    The first call validates the operator preview and creates a durable job. Later
    calls continue that job. Acquisition owns these calls, preserving sampling
    priority while making progress durable across service restarts.
    """
    if confirmation != "DELETE":
        raise ValueError("type DELETE to confirm measurement deletion")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch_size must be positive")
    now = _stamp(_utcnow())
    with db._connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS deletion_jobs (
            preview_token TEXT PRIMARY KEY, cutoff_utc TEXT, max_sample_id INTEGER NOT NULL,
            total_rows INTEGER NOT NULL, deleted_rows INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL, started_utc TEXT NOT NULL)""")
        conn.execute("CREATE TABLE IF NOT EXISTS maintenance_leases (lease_id TEXT PRIMARY KEY, expires_utc TEXT NOT NULL)")
        lease_id = "web-clear:" + preview_token
        conn.execute("DELETE FROM maintenance_leases WHERE expires_utc<=?", (now,))
        other_lease = conn.execute("SELECT 1 FROM maintenance_leases WHERE lease_id!=? AND expires_utc>? LIMIT 1", (lease_id, now)).fetchone()
        if other_lease:
            raise ValueError("another historical deletion is in progress")
        job = conn.execute("SELECT * FROM deletion_jobs WHERE preview_token=?", (preview_token,)).fetchone()
        if job is None:
            preview = conn.execute("SELECT * FROM deletion_previews WHERE token=?", (preview_token,)).fetchone()
            if preview is None or to_utc(preview["expires_utc"]) <= _utcnow():
                raise ValueError("deletion preview is missing or expired")
            stats = _selection(conn, preview["cutoff_utc"], preview["max_sample_id"])
            if (stats[0], stats[1], stats[2]) != (preview["row_count"], preview["first_utc"], preview["last_utc"]):
                raise ValueError("history changed since preview; create a new preview")
            if _active_intersection(conn, preview["cutoff_utc"]):
                raise ValueError("cannot delete samples belonging to an active experiment")
            conn.execute("INSERT INTO deletion_jobs VALUES (?,?,?,?,0,'pending',?)",
                         (preview_token, preview["cutoff_utc"], preview["max_sample_id"], preview["row_count"], now))
            job = conn.execute("SELECT * FROM deletion_jobs WHERE preview_token=?", (preview_token,)).fetchone()
        if job["status"] == "complete":
            return {"complete": True, "deleted_rows": job["deleted_rows"], "total_rows": job["total_rows"]}
        conn.execute("INSERT INTO maintenance_leases VALUES (?,?) ON CONFLICT(lease_id) DO UPDATE SET expires_utc=excluded.expires_utc",
                     (lease_id, _stamp(_utcnow()+timedelta(minutes=30))))
        cutoff = job["cutoff_utc"]
        if _active_intersection(conn, cutoff):
            raise ValueError("active experiment began during deletion")
        conn.execute("""CREATE TABLE IF NOT EXISTS export_leases (
            lease_id TEXT PRIMARY KEY, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
            cutoff_sample_id INTEGER NOT NULL, expires_utc TEXT NOT NULL)""")
        if conn.execute("SELECT 1 FROM export_leases WHERE expires_utc>? LIMIT 1", (now,)).fetchone():
            raise ValueError("cannot delete while an export is in progress")
        time_clause, args = ("", ()) if cutoff is None else (" AND timestamp_utc < ?", (cutoff,))
        ids = [r[0] for r in conn.execute("SELECT sample_id FROM readings WHERE sample_id<=?" + time_clause +
                " ORDER BY timestamp_utc,sample_id LIMIT ?", (job["max_sample_id"], *args, batch_size)).fetchall()]
        if ids:
            marks = ",".join("?" for _ in ids)
            touched = [r[0] for r in conn.execute(f"SELECT DISTINCT cycle_id FROM readings WHERE sample_id IN ({marks})", ids)]
            affected = conn.execute(f"""SELECT DISTINCT e.experiment_id FROM experiments e JOIN readings r ON r.sample_id IN ({marks})
                WHERE r.sample_id>COALESCE(e.start_boundary_sample_id,e.start_sample_id,0)
                AND r.sample_id<=COALESCE(e.end_boundary_sample_id,e.end_sample_id,(SELECT MAX(sample_id) FROM readings))""", ids).fetchall()
            conn.execute(f"UPDATE experiments SET start_sample_id=NULL WHERE start_sample_id IN ({marks})", ids)
            conn.execute(f"UPDATE experiments SET end_sample_id=NULL WHERE end_sample_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM readings WHERE sample_id IN ({marks})", ids)
            if touched:
                cm = ",".join("?" for _ in touched)
                conn.execute(f"DELETE FROM sampling_cycles WHERE cycle_id IN ({cm}) AND NOT EXISTS (SELECT 1 FROM readings WHERE readings.cycle_id=sampling_cycles.cycle_id)", touched)
            for row in affected:
                conn.execute("INSERT INTO events(event_type,occurred_utc,experiment_id,details_json) VALUES ('history_partially_deleted',?,?,?)",
                    (now, row[0], json.dumps({"deleted_sample_ids": ids}, separators=(",", ":"))))
        deleted = int(job["deleted_rows"]) + len(ids)
        remaining = conn.execute("SELECT 1 FROM readings WHERE sample_id<=?" + time_clause + " LIMIT 1",
                                 (job["max_sample_id"], *args)).fetchone()
        complete = remaining is None
        conn.execute("UPDATE deletion_jobs SET deleted_rows=?,status=? WHERE preview_token=?",
                     (deleted, "complete" if complete else "pending", preview_token))
        if complete:
            conn.execute("INSERT INTO events(event_type,occurred_utc,details_json) VALUES ('history_deleted',?,?)",
                (now, json.dumps({"deleted_rows": deleted, "cutoff_utc": cutoff, "row_deletion_complete": True})))
            conn.execute("DELETE FROM deletion_previews WHERE token=?", (preview_token,))
            conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?", (lease_id,))
    return {"complete": complete, "deleted_rows": deleted, "total_rows": job["total_rows"]}


def _db_reclaimable_bytes(path):
    return _file_bytes(path)+_file_bytes(path+"-wal")


def _release_maintenance_lease(db,lease_id):
    try:
        with db._connection() as conn:
            conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?",(lease_id,))
    except sqlite3.Error:
        pass


def _delete_batches(db,preview,total,batch_size,batch_callback,progress,maintenance_id):
    deleted=0
    while deleted<total:
        with db._connection() as conn:
            conn.execute("UPDATE maintenance_leases SET expires_utc=? WHERE lease_id=?",
                         (_stamp(_utcnow()+timedelta(minutes=30)),maintenance_id))
            if _active_intersection(conn,preview["cutoff_utc"]):
                raise ValueError("active experiment began during deletion")
            time_clause,args=("",()) if preview["cutoff_utc"] is None else (" AND timestamp_utc < ?",(preview["cutoff_utc"],))
            ids=[r[0] for r in conn.execute("SELECT sample_id FROM readings WHERE sample_id<=?"+time_clause+
                " ORDER BY timestamp_utc,sample_id LIMIT ?",(preview["max_sample_id"],*args,batch_size)).fetchall()]
            if not ids:break
            marks=",".join("?" for _ in ids)
            affected=conn.execute(f"""SELECT DISTINCT e.experiment_id FROM experiments e
                JOIN readings r ON r.sample_id IN ({marks})
                WHERE COALESCE(e.start_boundary_sample_id,e.start_sample_id) IS NOT NULL
                  AND r.sample_id>COALESCE(e.start_boundary_sample_id,e.start_sample_id)
                  AND ((e.status='active' AND (COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NULL OR r.sample_id<=COALESCE(e.end_boundary_sample_id,e.end_sample_id)))
                       OR (e.status!='active' AND COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NOT NULL AND r.sample_id<=COALESCE(e.end_boundary_sample_id,e.end_sample_id)))""",ids).fetchall()
            conn.execute(f"UPDATE experiments SET start_sample_id=NULL WHERE start_sample_id IN ({marks})",ids)
            conn.execute(f"UPDATE experiments SET end_sample_id=NULL WHERE end_sample_id IN ({marks})",ids)
            touched=[r[0] for r in conn.execute(f"SELECT DISTINCT cycle_id FROM readings WHERE sample_id IN ({marks})",ids)]
            conn.execute(f"DELETE FROM readings WHERE sample_id IN ({marks})",ids)
            if touched:
                cm=",".join("?" for _ in touched)
                conn.execute(f"""DELETE FROM sampling_cycles WHERE cycle_id IN ({cm}) AND NOT EXISTS
                    (SELECT 1 FROM readings WHERE readings.cycle_id=sampling_cycles.cycle_id)""",touched)
            for exp in affected:
                conn.execute("INSERT INTO events(event_type,occurred_utc,experiment_id,details_json) VALUES ('history_partially_deleted',?,?,?)",
                    (_stamp(_utcnow()),exp[0],json.dumps({"deleted_sample_ids":ids},separators=(",",":"))))
            deleted+=len(ids)
            progress["deleted"]=deleted
        if batch_callback:batch_callback(deleted,total)
