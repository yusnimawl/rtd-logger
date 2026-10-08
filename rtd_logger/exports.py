"""Chunked, fixed-cutoff CSV exports with a maintenance-protecting lease."""
from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

from .history import LOCAL_ZONE, _selection, _stamp, explicit_utc, to_utc, validate_range

CSV_COLUMNS = ("timestamp_utc", "timestamp_local", "boot_id", "cycle_id", "sample_id", "experiment_id", "channel",
               "temp_raw_c", "temp_corrected_c", "resistance_ohm", "fault", "calibration_id")


def neutralize_spreadsheet_text(value):
    """Prefix formula-like user text so spreadsheet applications treat it as text."""
    if value is None:
        return ""
    text = str(value)
    probe = text.lstrip(" \t\r\n")
    if probe.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def _csv_line(row):
    buff = io.StringIO(newline="")
    csv.writer(buff, lineterminator="\r\n").writerow(row)
    return buff.getvalue()


def export_csv(db, start_local, end_local, channels=None, cutoff_utc=None, *, chunk_size=1000,
               naive_timezone="Asia/Jakarta"):
    """Yield CSV text in bounded chunks, including every matching saved sample.

    A fixed maximum sample ID excludes later acquisitions. A short lease prevents
    retention from deleting the selected interval until iteration completes.
    """
    start, end = validate_range(start_local, end_local, naive_timezone=naive_timezone)
    selected = _selection(channels, "both")
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size < 1:
        raise ValueError("chunk_size must be a positive integer")
    if cutoff_utc is not None:
        end = min(end, explicit_utc(cutoff_utc))
        if end <= start:
            raise ValueError("cutoff leaves an empty export interval")
    lease_id = uuid.uuid4().hex
    with db._connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS export_leases (
            lease_id TEXT PRIMARY KEY, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
            cutoff_sample_id INTEGER NOT NULL, expires_utc TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS maintenance_leases (
            lease_id TEXT PRIMARY KEY, expires_utc TEXT NOT NULL)""")
        now = datetime.now(timezone.utc)
        conn.execute("DELETE FROM maintenance_leases WHERE expires_utc<=?", (_stamp(now),))
        if conn.execute("SELECT 1 FROM maintenance_leases WHERE expires_utc>? LIMIT 1", (_stamp(now),)).fetchone():
            raise ValueError("historical deletion is in progress; retry export after it completes")
        cutoff_id = conn.execute("SELECT COALESCE(MAX(sample_id),0) FROM readings").fetchone()[0]
        conn.execute("INSERT INTO export_leases VALUES (?,?,?,?,?)", (lease_id,_stamp(start),_stamp(end),cutoff_id,
                     _stamp(now+timedelta(hours=24))))
    def generate():
        try:
            yield _csv_line(CSV_COLUMNS)
            last_time, last_id = "", 0
            clause = " AND r.channel IN ("+",".join("?" for _ in selected)+")" if selected else ""
            while True:
                with db._connection() as conn:
                    conn.execute("UPDATE export_leases SET expires_utc=? WHERE lease_id=?",
                                 (_stamp(datetime.now(timezone.utc)+timedelta(hours=24)),lease_id))
                    rows = conn.execute(f"""SELECT r.timestamp_utc,r.sample_id,r.cycle_id,r.channel,r.temperature_raw_c,
                        r.temperature_corrected_c,r.resistance_ohm,r.fault,r.calibration_profile_id,c.boot_id,
                        (SELECT e.experiment_id FROM experiments e WHERE COALESCE(e.start_boundary_sample_id,e.start_sample_id)<r.sample_id
                         AND ((e.status='active' AND (COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NULL OR COALESCE(e.end_boundary_sample_id,e.end_sample_id)>=r.sample_id))
                              OR (e.status!='active' AND COALESCE(e.end_boundary_sample_id,e.end_sample_id) IS NOT NULL AND COALESCE(e.end_boundary_sample_id,e.end_sample_id)>=r.sample_id))
                         ORDER BY COALESCE(e.start_boundary_sample_id,e.start_sample_id) DESC LIMIT 1) AS experiment_id
                        FROM readings r JOIN sampling_cycles c USING(cycle_id)
                        WHERE r.timestamp_utc>=? AND r.timestamp_utc<? AND r.sample_id<=?
                          AND (r.timestamp_utc>? OR (r.timestamp_utc=? AND r.sample_id>?)) {clause}
                        ORDER BY r.timestamp_utc,r.sample_id,r.channel LIMIT ?""",
                        (_stamp(start),_stamp(end),cutoff_id,last_time,last_time,last_id,*selected,chunk_size)).fetchall()
                if not rows:
                    break
                for row in rows:
                    utc = to_utc(row["timestamp_utc"])
                    local = utc.astimezone(LOCAL_ZONE).isoformat(timespec="microseconds")
                    experiment = neutralize_spreadsheet_text(row["experiment_id"] or "")
                    fields = (row["timestamp_utc"], local, neutralize_spreadsheet_text(row["boot_id"]), row["cycle_id"], row["sample_id"],
                              experiment, neutralize_spreadsheet_text(row["channel"]), row["temperature_raw_c"],
                              row["temperature_corrected_c"], row["resistance_ohm"],
                              neutralize_spreadsheet_text(row["fault"]),
                              neutralize_spreadsheet_text(row["calibration_profile_id"] or ""))
                    yield _csv_line(fields)
                    last_time, last_id = row["timestamp_utc"], row["sample_id"]
        finally:
            with db._connection() as conn:
                conn.execute("DELETE FROM export_leases WHERE lease_id=?", (lease_id,))
    return generate()
