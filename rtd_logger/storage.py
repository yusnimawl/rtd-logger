"""Durable SQLite storage for continuous RTD samples."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
import os
import sqlite3
import json
import uuid
import math
from pathlib import Path

from .sensor import SensorReading


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class StorageHealth:
    healthy: bool
    heartbeat_utc: str | None
    last_cycle_id: int | None
    error: str | None
    stale: bool


class Database:
    """Small connection-per-operation repository; each cycle is one FULL sync transaction."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = str(path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def _connection(self):
        """Commit/rollback one operation and always close its connection."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            # Takes effect for newly created databases. Existing SQLite files
            # need an explicit offline migration to convert their page layout.
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS service_runs (
                    run_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL,
                    started_utc TEXT NOT NULL, stopped_utc TEXT
                );
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    started_utc TEXT NOT NULL, ended_utc TEXT,
                    status TEXT NOT NULL CHECK(status IN ('active','completed','interrupted')),
                    calibration_profile_id TEXT,
                    start_command_id TEXT NOT NULL UNIQUE,
                    start_sample_id INTEGER REFERENCES readings(sample_id),
                    stop_command_id TEXT UNIQUE,
                    end_sample_id INTEGER REFERENCES readings(sample_id),
                    end_time_label TEXT
                    ,start_boundary_sample_id INTEGER
                    ,end_boundary_sample_id INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_experiment
                    ON experiments(status) WHERE status='active';
                CREATE TABLE IF NOT EXISTS commands (
                    command_id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','succeeded','failed','expired')),
                    created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL,
                    result_json TEXT, error TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL, occurred_utc TEXT NOT NULL,
                    experiment_id TEXT REFERENCES experiments(experiment_id),
                    command_id TEXT, details_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_time ON events(occurred_utc);
                CREATE TABLE IF NOT EXISTS sampling_cycles (
                    cycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    boot_id TEXT NOT NULL, run_id TEXT,
                    timestamp_utc TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES service_runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS readings (
                    sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id INTEGER NOT NULL REFERENCES sampling_cycles(cycle_id) ON DELETE CASCADE,
                    channel TEXT NOT NULL, timestamp_utc TEXT NOT NULL,
                    temperature_raw_c REAL, resistance_ohm REAL, fault TEXT NOT NULL,
                    temperature_corrected_c REAL, calibration_profile_id TEXT,
                    calibration_extrapolated INTEGER NOT NULL DEFAULT 0 CHECK(calibration_extrapolated IN (0,1)),
                    ic_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                    UNIQUE(cycle_id, channel)
                );
                CREATE INDEX IF NOT EXISTS idx_readings_timestamp ON readings(timestamp_utc);
                CREATE INDEX IF NOT EXISTS idx_readings_channel_sample ON readings(channel, sample_id);
                CREATE TABLE IF NOT EXISTS storage_health (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), heartbeat_utc TEXT,
                    last_cycle_id INTEGER, error TEXT
                );
                INSERT OR IGNORE INTO storage_health(singleton) VALUES (1);
            """)
            self._migrate_task3_schema(conn)
            self._migrate_task4_schema(conn)
            self._migrate_task5_schema(conn)
            self._migrate_hardware_status_schema(conn)

    @staticmethod
    def _migrate_hardware_status_schema(conn):
        """Add persisted MAX31865 register communication status to old databases."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(readings)")}
        if "ic_status" not in columns:
            conn.execute("ALTER TABLE readings ADD COLUMN ic_status TEXT NOT NULL DEFAULT 'UNKNOWN'")

    @staticmethod
    def _migrate_task5_schema(conn):
        """Keep experiment marker boundaries when retention removes FK samples."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(experiments)")}
        for name in ("start_boundary_sample_id", "end_boundary_sample_id"):
            if name not in columns:
                conn.execute(f"ALTER TABLE experiments ADD COLUMN {name} INTEGER")
        conn.execute("UPDATE experiments SET start_boundary_sample_id=start_sample_id WHERE start_boundary_sample_id IS NULL")
        conn.execute("""UPDATE experiments SET end_boundary_sample_id=COALESCE(end_sample_id,
            (SELECT MAX(r.sample_id) FROM readings r WHERE r.timestamp_utc<=experiments.ended_utc))
            WHERE end_boundary_sample_id IS NULL AND status!='active'""")

    @staticmethod
    def _migrate_task4_schema(conn):
        """Add corrected-value columns and calibration evidence tables in place."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(readings)")}
        additions = {
            "temperature_corrected_c": "REAL",
            "calibration_profile_id": "TEXT",
            "calibration_extrapolated": "INTEGER NOT NULL DEFAULT 0 CHECK(calibration_extrapolated IN (0,1))",
        }
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE readings ADD COLUMN {name} {definition}")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS calibration_captures (
                capture_id TEXT PRIMARY KEY, created_utc TEXT NOT NULL,
                channels_json TEXT NOT NULL, snapshot_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calibration_points (
                point_id TEXT PRIMARY KEY, capture_id TEXT NOT NULL REFERENCES calibration_captures(capture_id),
                channel TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('fit','validation')),
                original_c REAL NOT NULL, reference_c REAL NOT NULL, capture_utc TEXT NOT NULL,
                excluded INTEGER NOT NULL DEFAULT 0, exclusion_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS calibration_profiles (
                profile_id TEXT PRIMARY KEY, created_utc TEXT NOT NULL,
                reference_metadata_json TEXT NOT NULL, channel_metadata_json TEXT NOT NULL,
                acceptance_threshold_c REAL NOT NULL, fit_points_json TEXT NOT NULL,
                validation_results_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calibration_profile_channels (
                profile_id TEXT NOT NULL REFERENCES calibration_profiles(profile_id),
                channel TEXT NOT NULL, a REAL NOT NULL, b REAL NOT NULL,
                rmse_c REAL NOT NULL, max_abs_residual_c REAL NOT NULL,
                min_c REAL NOT NULL, max_c REAL NOT NULL,
                validation_count INTEGER NOT NULL, validation_pass_count INTEGER NOT NULL,
                PRIMARY KEY(profile_id, channel)
            );
            CREATE TABLE IF NOT EXISTS calibration_activation_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL, profile_id TEXT REFERENCES calibration_profiles(profile_id),
                previous_profile_id TEXT, action TEXT NOT NULL,
                occurred_utc TEXT NOT NULL, command_id TEXT
            );
            CREATE TABLE IF NOT EXISTS active_calibrations (
                channel TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES calibration_profiles(profile_id),
                activated_utc TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS calibration_profiles_no_update
            BEFORE UPDATE ON calibration_profiles BEGIN SELECT RAISE(ABORT, 'calibration profiles are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_profiles_no_delete
            BEFORE DELETE ON calibration_profiles BEGIN SELECT RAISE(ABORT, 'calibration profiles are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_profile_channels_no_update
            BEFORE UPDATE ON calibration_profile_channels BEGIN SELECT RAISE(ABORT, 'calibration profile channels are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_profile_channels_no_delete
            BEFORE DELETE ON calibration_profile_channels BEGIN SELECT RAISE(ABORT, 'calibration profile channels are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_points_no_update
            BEFORE UPDATE ON calibration_points BEGIN SELECT RAISE(ABORT, 'calibration evidence is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_points_no_delete
            BEFORE DELETE ON calibration_points BEGIN SELECT RAISE(ABORT, 'calibration evidence is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_captures_no_update
            BEFORE UPDATE ON calibration_captures BEGIN SELECT RAISE(ABORT, 'calibration captures are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS calibration_captures_no_delete
            BEFORE DELETE ON calibration_captures BEGIN SELECT RAISE(ABORT, 'calibration captures are immutable'); END;
        """)

    @staticmethod
    def _migrate_task3_schema(conn):
        """Safely add the experiment sample boundary to databases from early Task 3."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(experiments)")}
        if "start_sample_id" not in columns:
            conn.execute("ALTER TABLE experiments ADD COLUMN start_sample_id INTEGER REFERENCES readings(sample_id)")
            # The original start boundary was not recorded. At migration, exclude
            # all existing readings so recovery cannot claim a pre-boundary sample.
            maximum = conn.execute("SELECT MAX(sample_id) FROM readings").fetchone()[0]
            conn.execute("UPDATE experiments SET start_sample_id=? WHERE start_sample_id IS NULL", (maximum,))
        # Reserve command IDs used by the pre-migration direct marker API, so a
        # queued action cannot reuse one for a different operation.
        rows = conn.execute("SELECT * FROM experiments").fetchall()
        for row in rows:
            start_payload = json.dumps({"name": row["name"]}, sort_keys=True, separators=(",", ":"))
            conn.execute("""INSERT OR IGNORE INTO commands
                (command_id,kind,payload_json,state,created_utc,updated_utc,result_json)
                VALUES (?, 'start_experiment', ?, 'succeeded', ?, ?, ?)""",
                (row["start_command_id"], start_payload, row["started_utc"], row["started_utc"],
                 json.dumps({"experiment_id": row["experiment_id"]}, sort_keys=True)))
            if row["stop_command_id"]:
                conn.execute("""INSERT OR IGNORE INTO commands
                    (command_id,kind,payload_json,state,created_utc,updated_utc,result_json)
                    VALUES (?, 'stop_experiment', '{}', 'succeeded', ?, ?, ?)""",
                    (row["stop_command_id"], row["ended_utc"] or row["started_utc"],
                     row["ended_utc"] or row["started_utc"],
                     json.dumps({"experiment_id": row["experiment_id"]}, sort_keys=True)))

    def start_run(self, run_id: str, boot_id: str) -> None:
        with self._connection() as conn:
            prior = conn.execute("SELECT boot_id FROM service_runs ORDER BY rowid DESC LIMIT 1").fetchone()
            self._expire_pending(conn, "acquisition service restarted")
            conn.execute("INSERT INTO service_runs(run_id,boot_id,started_utc) VALUES (?,?,?)",
                         (run_id, boot_id, _utc_now()))
            self._event(conn, "service_run_started", {"run_id": run_id, "boot_id": boot_id})
            if prior is not None and prior["boot_id"] != boot_id:
                row = conn.execute("SELECT MAX(sample_id) AS sample_id FROM readings").fetchone()
                self._recover_open_experiment(conn, row["sample_id"] if row else None)

    def stop_run(self, run_id: str) -> None:
        with self._connection() as conn:
            now = _utc_now()
            conn.execute("UPDATE service_runs SET stopped_utc=? WHERE run_id=?", (now, run_id))
            self._event(conn, "service_run_stopped", {"run_id": run_id}, occurred_utc=now)

    def save_cycle(self, boot_id: str, readings: list[SensorReading], run_id: str | None = None) -> int:
        """Persist a complete sequential sampling cycle atomically and return its cycle ID."""
        if not boot_id:
            raise ValueError("boot_id is required")
        try:
            with self._connection() as conn:
                cycle_time = _utc_now()
                cur = conn.execute("INSERT INTO sampling_cycles(boot_id,run_id,timestamp_utc) VALUES (?,?,?)",
                                   (boot_id, run_id, cycle_time))
                cycle_id = int(cur.lastrowid)
                for reading in readings:
                    ic_status = getattr(reading, "ic_status", "UNKNOWN") or "UNKNOWN"
                    if ic_status not in {"IC OK", "CHECK FAILED", "BUS ERROR", "UNKNOWN"}:
                        raise ValueError(f"invalid IC status: {ic_status!r}")
                    stamp = reading.timestamp_utc
                    # Validate that timestamps are explicit UTC instants before persisting.
                    parsed = datetime.fromisoformat(stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp)
                    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
                        raise ValueError(f"reading timestamp must be UTC: {stamp!r}")
                    # Store one canonical spelling so indexed lexical ranges and
                    # ordering treat Z and +00:00 inputs as the same instant.
                    stamp = parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
                    original = None
                    if reading.temperature_raw_c is not None:
                        try:
                            original = float(reading.temperature_raw_c)
                        except (TypeError, ValueError, OverflowError) as exc:
                            raise ValueError("original temperature must be finite") from exc
                        if not math.isfinite(original):
                            raise ValueError("original temperature must be finite")
                    resistance = None
                    if reading.resistance_ohm is not None:
                        try:
                            resistance = float(reading.resistance_ohm)
                        except (TypeError, ValueError, OverflowError) as exc:
                            raise ValueError("resistance must be finite") from exc
                        if not math.isfinite(resistance):
                            raise ValueError("resistance must be finite")
                    corrected = None
                    profile_id = None
                    extrapolated = 0
                    if not reading.fault and original is not None:
                        active = conn.execute("""SELECT a.profile_id,c.a,c.b,c.min_c,c.max_c
                            FROM active_calibrations a JOIN calibration_profile_channels c
                            ON c.profile_id=a.profile_id AND c.channel=a.channel WHERE a.channel=?""",
                            (reading.channel,)).fetchone()
                        if active is not None:
                            corrected = active["a"] * original + active["b"]
                            if not math.isfinite(corrected):
                                raise ValueError("corrected temperature is nonfinite")
                            extrapolated = int(original < active["min_c"] or original > active["max_c"])
                            profile_id = active["profile_id"]
                    conn.execute("""INSERT INTO readings
                        (cycle_id,channel,timestamp_utc,temperature_raw_c,resistance_ohm,fault,
                         temperature_corrected_c,calibration_profile_id,calibration_extrapolated,ic_status)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""", (cycle_id, reading.channel, stamp,
                        original, resistance, reading.fault or "",
                        corrected, profile_id, extrapolated, ic_status))
                conn.execute("UPDATE storage_health SET heartbeat_utc=?,last_cycle_id=?,error=NULL WHERE singleton=1",
                             (_utc_now(), cycle_id))
                return cycle_id
        except Exception as exc:
            # Best effort error state; original database error remains visible to caller.
            try:
                with self._connection() as conn:
                    conn.execute("UPDATE storage_health SET heartbeat_utc=?,error=? WHERE singleton=1",
                                 (_utc_now(), f"{type(exc).__name__}: {exc}"))
            except Exception:
                pass
            raise

    def health(self, stale_after_s: float = 5.0) -> StorageHealth:
        with self._connection() as conn:
            row = conn.execute("SELECT heartbeat_utc,last_cycle_id,error FROM storage_health WHERE singleton=1").fetchone()
        heartbeat = row["heartbeat_utc"]
        if heartbeat:
            parsed = datetime.fromisoformat(heartbeat[:-1] + "+00:00" if heartbeat.endswith("Z") else heartbeat)
            stale = (datetime.now(timezone.utc) - parsed).total_seconds() > stale_after_s
        else:
            stale = True
        return StorageHealth(healthy=row["error"] is None and not stale, heartbeat_utc=heartbeat,
                             last_cycle_id=row["last_cycle_id"], error=row["error"], stale=stale)

    def capture_latest(self, channels, *, max_age_s: float = 5.0, window_s: float = 60.0):
        """Freeze the latest completed original readings before reference entry."""
        from .calibration import CalibrationCapture
        selected = tuple(dict.fromkeys(str(channel).strip() for channel in channels))
        if not selected or any(not channel for channel in selected):
            raise ValueError("at least one non-empty channel is required")
        if not math.isfinite(float(max_age_s)) or max_age_s < 0 or not math.isfinite(float(window_s)) or window_s < 0:
            raise ValueError("capture age and window must be finite and nonnegative")
        placeholders = ",".join("?" for _ in selected)
        with self._connection() as conn:
            cycle = conn.execute("SELECT MAX(cycle_id) FROM sampling_cycles").fetchone()[0]
            if cycle is None:
                raise ValueError("no completed sampling cycle is available")
            rows = conn.execute(f"SELECT * FROM readings WHERE cycle_id=? AND channel IN ({placeholders})",
                                (cycle, *selected)).fetchall()
            by_channel = {row["channel"]: row for row in rows}
            if set(by_channel) != set(selected):
                raise ValueError("latest completed cycle does not contain every selected channel")
            now = datetime.now(timezone.utc)
            snapshot = {}
            for channel in selected:
                row = by_channel[channel]
                parsed = datetime.fromisoformat(row["timestamp_utc"].replace("Z", "+00:00"))
                age = (now - parsed).total_seconds()
                if age < 0 or age > max_age_s:
                    raise ValueError(f"latest reading for {channel} is stale")
                if row["fault"] or row["temperature_raw_c"] is None:
                    raise ValueError(f"latest reading for {channel} is faulted or has no original temperature")
                if not math.isfinite(float(row["temperature_raw_c"])):
                    raise ValueError(f"latest reading for {channel} has a nonfinite original temperature")
                if row["resistance_ohm"] is not None and not math.isfinite(float(row["resistance_ohm"])):
                    raise ValueError(f"latest reading for {channel} has nonfinite resistance")
                cutoff = (parsed.timestamp() - window_s)
                window_rows = conn.execute("""SELECT timestamp_utc,temperature_raw_c,fault FROM readings
                    WHERE channel=? AND timestamp_utc>=? AND sample_id<=? ORDER BY sample_id DESC""",
                    (channel, datetime.fromtimestamp(cutoff, timezone.utc).isoformat().replace("+00:00", "Z"), row["sample_id"])).fetchall()
                snapshot[channel] = {
                    "sample_id": row["sample_id"], "original_c": row["temperature_raw_c"],
                    "timestamp_utc": row["timestamp_utc"], "fault": row["fault"], "age_s": age,
                    "window": [dict(item) for item in reversed(window_rows)],
                }
            capture_id = str(uuid.uuid4())
            created = _utc_now()
            conn.execute("INSERT INTO calibration_captures VALUES (?,?,?,?)",
                         (capture_id, created, json.dumps(selected), json.dumps(snapshot, sort_keys=True)))
        return CalibrationCapture(capture_id, created, max(item["age_s"] for item in snapshot.values()), snapshot)

    def add_calibration_reference(self, capture_id: str, channel: str, reference_c: float, *,
                                  role: str = "fit", excluded: bool = False,
                                  exclusion_reason: str | None = None) -> str:
        """Attach an entered reference to the already frozen capture snapshot."""
        if role not in ("fit", "validation"):
            raise ValueError("role must be 'fit' or 'validation'")
        if role == "validation" and excluded:
            raise ValueError("independent validation points cannot be excluded")
        try:
            reference = float(reference_c)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("reference temperature must be finite") from exc
        if not math.isfinite(reference):
            raise ValueError("reference temperature must be finite")
        if excluded and (not isinstance(exclusion_reason, str) or not exclusion_reason.strip()):
            raise ValueError("an exclusion reason is required for excluded points")
        with self._connection() as conn:
            capture = conn.execute("SELECT snapshot_json FROM calibration_captures WHERE capture_id=?", (capture_id,)).fetchone()
            if capture is None:
                raise ValueError("unknown calibration capture")
            snapshot = json.loads(capture["snapshot_json"])
            if channel not in snapshot:
                raise ValueError("channel was not included in the frozen capture")
            reading = snapshot[channel]
            if reading["fault"] or reading["original_c"] is None:
                raise ValueError("faulted captures cannot be calibration evidence")
            point_id = str(uuid.uuid4())
            conn.execute("""INSERT INTO calibration_points
                (point_id,capture_id,channel,role,original_c,reference_c,capture_utc,excluded,exclusion_reason)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (point_id, capture_id, channel, role, reading["original_c"], reference,
                 reading["timestamp_utc"], int(bool(excluded)), exclusion_reason.strip() if exclusion_reason else None))
            return point_id

    def create_calibration_profile(self, fit_points, validation_points, *,
                                   reference_metadata=None, channel_metadata=None,
                                   acceptance_threshold_c: float = 0.5,
                                   exclusions=None) -> str:
        """Create an immutable profile from saved fit and validation point IDs.

        A caller cannot substitute temperatures or timestamps: each ID must
        resolve to an immutable point attached to an immutable capture. Point
        role is assigned when the reference is entered and checked here.
        """
        from .calibration import CalibrationPoint, fit_linear
        threshold = float(acceptance_threshold_c)
        if not math.isfinite(threshold) or threshold < 0:
            raise ValueError("acceptance threshold must be finite and nonnegative")
        reference_metadata = reference_metadata or {}
        channel_metadata = channel_metadata or {}
        if not isinstance(reference_metadata, dict) or not isinstance(channel_metadata, dict):
            raise ValueError("reference and channel metadata must be objects")
        required_reference = ("model", "certificate", "uncertainty")
        for field in required_reference:
            value = reference_metadata.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"reference metadata requires non-empty {field!r}; use 'not recorded' when unknown")
        exclusions = exclusions or {}
        fit_by_channel, val_by_channel = {}, {}
        if not fit_points or not validation_points:
            raise ValueError("fit and independent validation point IDs are both required")
        if any(not isinstance(point_id, str) or not point_id.strip() for point_id in (*fit_points, *validation_points)):
            raise ValueError("profile inputs must be saved calibration point IDs")
        if len(set(fit_points)) != len(fit_points) or len(set(validation_points)) != len(validation_points):
            raise ValueError("a calibration point ID may appear only once")
        if set(fit_points) & set(validation_points):
            raise ValueError("fit and validation point IDs must be disjoint")
        all_ids = tuple(dict.fromkeys((*fit_points, *validation_points)))
        placeholders = ",".join("?" for _ in all_ids)
        with self._connection() as conn:
            saved_rows = conn.execute(f"SELECT * FROM calibration_points WHERE point_id IN ({placeholders})",
                                      all_ids).fetchall()
        saved = {row["point_id"]: row for row in saved_rows}
        if set(saved) != set(all_ids):
            raise ValueError("every profile point must resolve to saved calibration evidence")
        if any(saved[pid]["role"] != "fit" for pid in fit_points):
            raise ValueError("fit inputs must be saved with role='fit'")
        if any(saved[pid]["role"] != "validation" for pid in validation_points):
            raise ValueError("validation inputs must be saved with role='validation'")
        fit_capture_ids = {saved[pid]["capture_id"] for pid in fit_points}
        val_capture_ids = {saved[pid]["capture_id"] for pid in validation_points}
        if fit_capture_ids & val_capture_ids:
            raise ValueError("fit and validation evidence must come from disjoint captures")
        all_capture_ids = tuple(fit_capture_ids | val_capture_ids)
        capture_placeholders = ",".join("?" for _ in all_capture_ids)
        with self._connection() as conn:
            capture_rows = conn.execute(
                f"SELECT capture_id,snapshot_json FROM calibration_captures WHERE capture_id IN ({capture_placeholders})",
                all_capture_ids).fetchall()
        captures = {row["capture_id"]: json.loads(row["snapshot_json"]) for row in capture_rows}
        fit_sample_ids, validation_sample_ids = {}, {}
        for point_id in fit_points:
            row = saved[point_id]
            sample_id = captures[row["capture_id"]][row["channel"]]["sample_id"]
            fit_sample_ids.setdefault(row["channel"], set()).add(sample_id)
        for point_id in validation_points:
            row = saved[point_id]
            sample_id = captures[row["capture_id"]][row["channel"]]["sample_id"]
            validation_sample_ids.setdefault(row["channel"], set()).add(sample_id)
        for channel in fit_sample_ids:
            if fit_sample_ids[channel] & validation_sample_ids.get(channel, set()):
                raise ValueError(f"fit and validation points for {channel} must use distinct measurement samples")
        def to_point(row):
            return CalibrationPoint(row["channel"], row["original_c"], row["reference_c"], row["capture_utc"])
        fit_by_channel, val_by_channel = {}, {}
        for point_id in fit_points:
            row = saved[point_id]
            fit_by_channel.setdefault(row["channel"], []).append((point_id, to_point(row), bool(row["excluded"]), row["exclusion_reason"]))
        for point_id in validation_points:
            row = saved[point_id]
            val_by_channel.setdefault(row["channel"], []).append((point_id, to_point(row)))
        if set(fit_by_channel) != set(val_by_channel):
            raise ValueError("each fitted channel needs independent validation points")
        required_channel_fields = ("channel_identity", "probe_identity", "module_configuration", "wiring_configuration")
        for channel in fit_by_channel:
            metadata = channel_metadata.get(channel)
            if not isinstance(metadata, dict):
                raise ValueError(f"channel metadata required for {channel}")
            for field in required_channel_fields:
                value = metadata.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"channel {channel} metadata requires non-empty {field!r}; use 'not recorded' when unknown")
        fits = {}
        fit_evidence = {}
        for channel, rows in fit_by_channel.items():
            channel_exclusions = exclusions.get(channel, {})
            if not isinstance(channel_exclusions, dict):
                raise ValueError("exclusions must map channel names to point-ID/reason mappings")
            by_id = {point_id: (point, excluded, saved_reason) for point_id, point, excluded, saved_reason in rows}
            if not set(channel_exclusions) <= set(by_id):
                raise ValueError(f"exclusion names unknown fit point for {channel}")
            if any(not isinstance(reason, str) or not reason.strip() for reason in channel_exclusions.values()):
                raise ValueError("each excluded point requires a reason")
            accepted = [point for point_id, (point, excluded, _) in by_id.items()
                        if not excluded and point_id not in channel_exclusions]
            if not accepted:
                raise ValueError(f"no accepted fit points for {channel}")
            fit = fit_linear(accepted)
            fits[channel] = fit
            point_residual = {point: residual for point, residual in zip(accepted, fit.residuals_c)}
            fit_evidence[channel] = []
            for point_id, point, initially_excluded, saved_reason in rows:
                explicit_reason = channel_exclusions.get(point_id)
                excluded = initially_excluded or point_id in channel_exclusions
                fit_evidence[channel].append({"point_id": point_id, **point.__dict__, "excluded": excluded,
                    "exclusion_reason": explicit_reason or saved_reason,
                    "fit_residual_c": None if excluded else point_residual[point]})
        results = {}
        for channel, validation_rows in val_by_channel.items():
            points = [point for _, point in validation_rows]
            fit = fits[channel]
            errors = tuple((fit.a * p.original_c + fit.b) - p.reference_c for p in points)
            if not all(math.isfinite(error) for error in errors):
                raise ValueError("validation produced nonfinite error")
            results[channel] = {"points": [{"point_id": point_id, **p.__dict__, "signed_error_c": error,
                                             "absolute_error_c": abs(error),
                                             "passed": abs(error) <= threshold}
                                            for (point_id, p), error in zip(validation_rows, errors)],
                                "errors_c": errors, "abs_errors_c": tuple(abs(e) for e in errors),
                                "count": len(errors), "pass_count": sum(abs(e) <= threshold for e in errors)}
        profile_id, created = str(uuid.uuid4()), _utc_now()
        fit_json = fit_evidence
        validation_json = {c: results[c] for c in results}
        with self._connection() as conn:
            conn.execute("INSERT INTO calibration_profiles VALUES (?,?,?,?,?,?,?)", (profile_id, created,
                json.dumps(reference_metadata, sort_keys=True), json.dumps(channel_metadata, sort_keys=True), threshold,
                json.dumps(fit_json, sort_keys=True), json.dumps(validation_json, sort_keys=True)))
            for channel, fit in fits.items():
                result = results[channel]
                conn.execute("""INSERT INTO calibration_profile_channels
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (profile_id, channel, fit.a, fit.b, fit.rmse_c, fit.max_abs_residual_c,
                     fit.min_c, fit.max_c, result["count"], result["pass_count"]))
        return profile_id

    def get_calibration_profile(self, profile_id: str):
        with self._connection() as conn:
            profile = conn.execute("SELECT * FROM calibration_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if profile is None:
                return None
            result = dict(profile)
            result["reference_metadata"] = json.loads(result.pop("reference_metadata_json"))
            result["channel_metadata"] = json.loads(result.pop("channel_metadata_json"))
            result["fit_points"] = json.loads(result.pop("fit_points_json"))
            result["validation_results"] = json.loads(result.pop("validation_results_json"))
            result["channels"] = [dict(row) for row in conn.execute(
                "SELECT * FROM calibration_profile_channels WHERE profile_id=? ORDER BY channel", (profile_id,))]
            return result

    def activate_calibration_profile(self, profile_id: str, *, channels=None, command_id: str | None = None):
        """Activate validated profile channels for future cycles; activation is audited."""
        with self._connection() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE status='active'").fetchone():
                raise ValueError("calibration cannot be activated during an active experiment")
            rows = conn.execute("SELECT * FROM calibration_profile_channels WHERE profile_id=? ORDER BY channel",
                                (profile_id,)).fetchall()
            if not rows:
                raise ValueError("unknown calibration profile")
            chosen = set(channels) if channels is not None else {row["channel"] for row in rows}
            known = {row["channel"] for row in rows}
            if not chosen or not chosen <= known:
                raise ValueError("requested channels are not present in the profile")
            for row in rows:
                if row["channel"] not in chosen:
                    continue
                if row["validation_count"] < 1 or row["validation_pass_count"] < 1:
                    raise ValueError(f"channel {row['channel']} has no passing independent validation point")
                previous = conn.execute("SELECT profile_id FROM active_calibrations WHERE channel=?",
                                        (row["channel"],)).fetchone()
                prior_id = previous["profile_id"] if previous else None
                now = _utc_now()
                conn.execute("""INSERT INTO active_calibrations(channel,profile_id,activated_utc) VALUES (?,?,?)
                    ON CONFLICT(channel) DO UPDATE SET profile_id=excluded.profile_id,activated_utc=excluded.activated_utc""",
                    (row["channel"], profile_id, now))
                conn.execute("""INSERT INTO calibration_activation_events
                    (channel,profile_id,previous_profile_id,action,occurred_utc,command_id)
                    VALUES (?,?,?,'activate',?,?)""", (row["channel"], profile_id, prior_id, now, command_id))
                self._event(conn, "calibration_activated", {"profile_id": profile_id, "channel": row["channel"],
                    "previous_profile_id": prior_id}, command_id=command_id, occurred_utc=now)
        return tuple(sorted(chosen))

    def revert_calibration_profile(self, channel: str, profile_id: str | None = None, *, command_id: str | None = None):
        """Revert to the previous profile (or explicitly selected prior profile) for future readings."""
        with self._connection() as conn:
            if conn.execute("SELECT 1 FROM experiments WHERE status='active'").fetchone():
                raise ValueError("calibration cannot be reverted during an active experiment")
            current = conn.execute("SELECT profile_id FROM active_calibrations WHERE channel=?", (channel,)).fetchone()
            if current is None:
                raise ValueError(f"channel {channel} has no active profile")
            prior_id = current["profile_id"]
            if profile_id is None:
                previous = conn.execute("""SELECT previous_profile_id FROM calibration_activation_events
                    WHERE channel=? AND profile_id=? AND previous_profile_id IS NOT NULL ORDER BY event_id DESC LIMIT 1""",
                    (channel, prior_id)).fetchone()
                target = previous["previous_profile_id"] if previous else None
            else:
                target = profile_id
            if target is None:
                conn.execute("DELETE FROM active_calibrations WHERE channel=?", (channel,))
            else:
                valid = conn.execute("SELECT 1 FROM calibration_profile_channels WHERE profile_id=? AND channel=?",
                                     (target, channel)).fetchone()
                if valid is None:
                    raise ValueError("reversion profile has no fit for this channel")
                validation = conn.execute("""SELECT validation_count,validation_pass_count
                    FROM calibration_profile_channels WHERE profile_id=? AND channel=?""",
                    (target, channel)).fetchone()
                if validation["validation_count"] < 1 or validation["validation_pass_count"] < 1:
                    raise ValueError(f"channel {channel} has no passing independent validation point")
                conn.execute("UPDATE active_calibrations SET profile_id=?,activated_utc=? WHERE channel=?",
                             (target, _utc_now(), channel))
            now = _utc_now()
            conn.execute("""INSERT INTO calibration_activation_events
                (channel,profile_id,previous_profile_id,action,occurred_utc,command_id)
                VALUES (?,?,?,'revert',?,?)""", (channel, target, prior_id, now, command_id))
            self._event(conn, "calibration_reverted", {"channel": channel, "profile_id": target,
                "previous_profile_id": prior_id}, command_id=command_id, occurred_utc=now)
        return target

    @staticmethod
    def _event(conn, event_type, details, *, experiment_id=None, command_id=None, occurred_utc=None):
        conn.execute("INSERT INTO events(event_type,occurred_utc,experiment_id,command_id,details_json) VALUES (?,?,?,?,?)",
                     (event_type, occurred_utc or _utc_now(), experiment_id, command_id,
                      json.dumps(details, sort_keys=True, separators=(",", ":"))))

    @staticmethod
    def _expire_pending(conn, reason):
        now = _utc_now()
        rows = conn.execute("SELECT command_id,kind,payload_json FROM commands WHERE state='pending'").fetchall()
        for row in rows:
            conn.execute("UPDATE commands SET state='expired',updated_utc=?,error=? WHERE command_id=? AND state='pending'",
                         (now, reason, row["command_id"]))
            Database._event(conn, "command_expired", {"kind": row["kind"], "reason": reason}, command_id=row["command_id"], occurred_utc=now)
            if row["kind"] == "clear_logs":
                tables = {item["name"] for item in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "deletion_jobs" in tables:
                    token = json.loads(row["payload_json"]).get("preview_token")
                    job = conn.execute("SELECT deleted_rows,total_rows FROM deletion_jobs WHERE preview_token=?", (token,)).fetchone()
                    if "maintenance_leases" in tables:
                        conn.execute("DELETE FROM maintenance_leases WHERE lease_id=?", ("web-clear:" + str(token),))
                    if job and job["deleted_rows"]:
                        conn.execute("UPDATE deletion_jobs SET status='interrupted' WHERE preview_token=?", (token,))
                        Database._event(conn,"history_deletion_interrupted",{"deleted_rows":job["deleted_rows"],"total_rows":job["total_rows"],"reason":reason},command_id=row["command_id"],occurred_utc=now)

    @staticmethod
    def _recover_open_experiment(conn, last_sample_id):
        experiment = conn.execute("SELECT experiment_id,start_sample_id,start_boundary_sample_id FROM experiments WHERE status='active'").fetchone()
        if experiment is None:
            return None
        stamp = None
        eligible = None
        if last_sample_id is not None:
            sample = conn.execute("""SELECT sample_id,timestamp_utc FROM readings
                WHERE sample_id<=? AND sample_id>? ORDER BY sample_id DESC LIMIT 1""",
                (last_sample_id, experiment["start_boundary_sample_id"] if experiment["start_boundary_sample_id"] is not None
                 else experiment["start_sample_id"] if experiment["start_sample_id"] is not None else 0)).fetchone()
            eligible = sample
        if eligible is not None:
            last_sample_id = sample["sample_id"]
            stamp = sample["timestamp_utc"]
            label = "last known sample"
        else:
            stamp = None
            last_sample_id = None
            label = "last known sample unavailable"
        conn.execute("UPDATE experiments SET status='interrupted',ended_utc=?,end_sample_id=?,end_boundary_sample_id=?,end_time_label=? WHERE experiment_id=?",
                     (stamp, last_sample_id, last_sample_id, label, experiment["experiment_id"]))
        Database._event(conn, "experiment_interrupted", {"end_sample_id": last_sample_id, "end_time_label": label, "ended_utc": stamp},
                        experiment_id=experiment["experiment_id"], occurred_utc=stamp or _utc_now())
        return experiment["experiment_id"]

    def recover_open_experiment(self, last_sample_id: int | None):
        with self._connection() as conn:
            if last_sample_id is not None and conn.execute(
                    "SELECT 1 FROM readings WHERE sample_id=?", (last_sample_id,)).fetchone() is None:
                raise ValueError(f"unknown last sample id: {last_sample_id}")
            return self._recover_open_experiment(conn, last_sample_id)

    def start_experiment(self, name: str, command_id: str):
        return self._direct_command("start_experiment", {"name": name}, command_id)

    def stop_experiment(self, command_id: str):
        return self._direct_command("stop_experiment", {}, command_id)

    def _direct_command(self, kind, payload, command_id):
        from .commands import validate_command
        payload = validate_command(kind, payload)
        if not isinstance(command_id, str) or not command_id.strip():
            raise ValueError("command_id is required")
        command_id = command_id.strip()
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        error = None
        result = None
        with self._connection() as conn:
            row = conn.execute("SELECT kind,payload_json,state,result_json,error FROM commands WHERE command_id=?",
                               (command_id,)).fetchone()
            if row:
                if row["kind"] != kind or row["payload_json"] != payload_json:
                    raise ValueError("command_id already exists with different action or payload")
                if row["state"] == "succeeded":
                    return json.loads(row["result_json"])["experiment_id"]
                if row["state"] != "pending":
                    raise ValueError(f"command cannot be replayed from {row['state']} state")
            else:
                now = _utc_now()
                conn.execute("INSERT INTO commands(command_id,kind,payload_json,state,created_utc,updated_utc) VALUES (?,?,?,'pending',?,?)",
                             (command_id, kind, payload_json, now, now))
            now = _utc_now()
            try:
                result = self._apply_command(conn, kind, payload, command_id, now)
            except (TypeError, ValueError, KeyError) as exc:
                error = str(exc)
                conn.execute("UPDATE commands SET state='failed',updated_utc=?,error=? WHERE command_id=? AND state='pending'",
                             (now, error, command_id))
                self._event(conn, "command_failed", {"kind": kind, "error": error}, command_id=command_id, occurred_utc=now)
            else:
                conn.execute("UPDATE commands SET state='succeeded',updated_utc=?,result_json=?,error=NULL WHERE command_id=? AND state='pending'",
                             (now, json.dumps(result, sort_keys=True), command_id))
                self._event(conn, "command_succeeded", {"kind": kind, "result": result}, command_id=command_id, occurred_utc=now)
        if error:
            raise ValueError(error)
        return result["experiment_id"]

    def enqueue_command(self, kind: str, payload: dict, command_id: str):
        from .commands import CommandKind, validate_command
        kind = CommandKind(kind).value
        normalized = validate_command(kind, payload)
        if not isinstance(command_id, str) or not command_id.strip():
            raise ValueError("command_id is required")
        command_id = command_id.strip()
        raw = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
        now = _utc_now()
        with self._connection() as conn:
            old = conn.execute("SELECT kind,payload_json FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if old:
                if old["kind"] != kind or old["payload_json"] != raw:
                    raise ValueError("command_id already exists with different content")
                return command_id
            conn.execute("INSERT INTO commands(command_id,kind,payload_json,state,created_utc,updated_utc) VALUES (?,?,?,'pending',?,?)",
                         (command_id, kind, raw, now, now))
        return command_id

    def process_commands(self):
        """Apply pending commands one at a time with their durable acknowledgement."""
        from .commands import validate_command
        done = []
        # Cleanup is deliberately a single bounded step per invocation. The
        # acquisition loop calls this after committing a sampling cycle.
        with self._connection() as conn:
            clear = conn.execute("SELECT * FROM commands WHERE state='pending' AND kind='clear_logs' ORDER BY created_utc,command_id LIMIT 1").fetchone()
        if clear is not None:
            try:
                payload = validate_command(clear["kind"], json.loads(clear["payload_json"]))
                from .retention import delete_logs_batch
                result = delete_logs_batch(self, payload["preview_token"], payload["confirmation"])
            except Exception as exc:
                with self._connection() as conn:
                    now = _utc_now()
                    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    job = conn.execute("SELECT deleted_rows,total_rows,status FROM deletion_jobs WHERE preview_token=?", (json.loads(clear["payload_json"]).get("preview_token"),)).fetchone() if "deletion_jobs" in tables else None
                    result = dict(job) if job else {}
                    result["error"] = str(exc)
                    conn.execute("UPDATE commands SET state='failed',updated_utc=?,error=?,result_json=? WHERE command_id=? AND state='pending'", (now,str(exc),json.dumps(result,sort_keys=True),clear["command_id"]))
                    self._event(conn,"command_failed",{"kind":"clear_logs","error":str(exc),"progress":result},command_id=clear["command_id"],occurred_utc=now)
                done.append((clear["command_id"], {"error": str(exc)}))
            else:
                with self._connection() as conn:
                    now = _utc_now()
                    if result["complete"]:
                        conn.execute("UPDATE commands SET state='succeeded',updated_utc=?,result_json=?,error=NULL WHERE command_id=? AND state='pending'", (now,json.dumps(result,sort_keys=True),clear["command_id"]))
                        self._event(conn,"command_succeeded",{"kind":"clear_logs","result":result},command_id=clear["command_id"],occurred_utc=now)
                    else:
                        conn.execute("UPDATE commands SET updated_utc=?,result_json=? WHERE command_id=? AND state='pending'", (now,json.dumps(result,sort_keys=True),clear["command_id"]))
                done.append((clear["command_id"], result))
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM commands WHERE state='pending' AND kind!='clear_logs' ORDER BY created_utc,command_id").fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                now = _utc_now()
                try:
                    payload = validate_command(row["kind"], payload)
                    result = self._apply_command(conn, row["kind"], payload, row["command_id"], now)
                    conn.execute("UPDATE commands SET state='succeeded',updated_utc=?,result_json=?,error=NULL WHERE command_id=? AND state='pending'",
                                 (now, json.dumps(result, sort_keys=True), row["command_id"]))
                    self._event(conn, "command_succeeded", {"kind": row["kind"], "result": result}, command_id=row["command_id"], occurred_utc=now)
                except (TypeError, ValueError, KeyError) as exc:
                    conn.execute("UPDATE commands SET state='failed',updated_utc=?,error=? WHERE command_id=? AND state='pending'",
                                 (now, str(exc), row["command_id"]))
                    self._event(conn, "command_failed", {"kind": row["kind"], "error": str(exc)}, command_id=row["command_id"], occurred_utc=now)
                    result = {"error": str(exc)}
                done.append((row["command_id"], result))
        return done

    def get_command(self, command_id: str):
        """Read a command acknowledgement as the typed commands.Command record."""
        from .commands import from_row
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
        return from_row(row) if row is not None else None

    def _apply_command(self, conn, kind, payload, command_id, now):
        if kind == "start_experiment":
            name = payload["name"].strip()
            if not name or len(name) > 200:
                raise ValueError("experiment name must contain 1 to 200 characters")
            existing = conn.execute("SELECT experiment_id FROM experiments WHERE start_command_id=?", (command_id,)).fetchone()
            if existing:
                return {"experiment_id": existing["experiment_id"]}
            if conn.execute("SELECT 1 FROM experiments WHERE status='active'").fetchone():
                raise ValueError("an experiment is already active")
            eid = str(uuid.uuid4())
            boundary = conn.execute("SELECT MAX(sample_id) FROM readings").fetchone()[0]
            conn.execute("INSERT INTO experiments(experiment_id,name,started_utc,status,start_command_id,start_sample_id,start_boundary_sample_id) VALUES (?,?,?,'active',?,?,?)",
                         (eid, name, now, command_id, boundary, boundary))
            self._event(conn, "experiment_started", {"name": name}, experiment_id=eid, command_id=command_id, occurred_utc=now)
            return {"experiment_id": eid}
        if kind == "stop_experiment":
            existing = conn.execute("SELECT experiment_id FROM experiments WHERE stop_command_id=?", (command_id,)).fetchone()
            if existing:
                return {"experiment_id": existing["experiment_id"]}
            active = conn.execute("SELECT experiment_id FROM experiments WHERE status='active'").fetchone()
            if active is None:
                raise ValueError("there is no active experiment")
            latest = conn.execute("SELECT sample_id,timestamp_utc FROM readings ORDER BY sample_id DESC LIMIT 1").fetchone()
            end_sample = latest["sample_id"] if latest else None
            conn.execute("UPDATE experiments SET status='completed',ended_utc=?,end_sample_id=?,end_boundary_sample_id=?,stop_command_id=? WHERE experiment_id=?",
                         (now, end_sample, end_sample, command_id, active["experiment_id"]))
            self._event(conn, "experiment_stopped", {}, experiment_id=active["experiment_id"], command_id=command_id, occurred_utc=now)
            return {"experiment_id": active["experiment_id"]}
        if kind == "activate_calibration":
            prior_events = conn.execute("SELECT details_json FROM events WHERE command_id=? AND event_type='calibration_activated'", (command_id,)).fetchall()
            if prior_events:
                return {"channels": sorted(json.loads(row["details_json"])["channel"] for row in prior_events)}
            if conn.execute("SELECT 1 FROM experiments WHERE status='active'").fetchone():
                raise ValueError("calibration cannot be activated during an active experiment")
            profile_id = payload["profile_id"]
            rows = conn.execute("SELECT * FROM calibration_profile_channels WHERE profile_id=? ORDER BY channel", (profile_id,)).fetchall()
            if not rows:
                raise ValueError("unknown calibration profile")
            chosen = set(payload["channels"]) if payload["channels"] is not None else {row["channel"] for row in rows}
            known = {row["channel"] for row in rows}
            if not chosen or not chosen <= known:
                raise ValueError("requested channels are not present in the profile")
            chosen_rows = [row for row in rows if row["channel"] in chosen]
            # Validate the entire requested activation set before the first
            # mutation. process_commands records failures in this transaction,
            # so partial writes here would otherwise be committed with failure.
            for row in chosen_rows:
                if row["validation_count"] < 1 or row["validation_pass_count"] < 1:
                    raise ValueError(f"channel {row['channel']} has no passing independent validation point")
            for row in chosen_rows:
                previous = conn.execute("SELECT profile_id FROM active_calibrations WHERE channel=?", (row["channel"],)).fetchone()
                prior_id = previous["profile_id"] if previous else None
                conn.execute("""INSERT INTO active_calibrations(channel,profile_id,activated_utc) VALUES (?,?,?)
                    ON CONFLICT(channel) DO UPDATE SET profile_id=excluded.profile_id,activated_utc=excluded.activated_utc""",
                    (row["channel"], profile_id, now))
                conn.execute("""INSERT INTO calibration_activation_events
                    (channel,profile_id,previous_profile_id,action,occurred_utc,command_id) VALUES (?,?,?,'activate',?,?)""",
                    (row["channel"], profile_id, prior_id, now, command_id))
                self._event(conn, "calibration_activated", {"profile_id": profile_id, "channel": row["channel"],
                    "previous_profile_id": prior_id}, command_id=command_id, occurred_utc=now)
            return {"channels": sorted(chosen), "profile_id": profile_id}
        if kind == "revert_calibration":
            prior_event = conn.execute("SELECT details_json FROM events WHERE command_id=? AND event_type='calibration_reverted' ORDER BY event_id DESC LIMIT 1", (command_id,)).fetchone()
            if prior_event:
                return json.loads(prior_event["details_json"])
            if conn.execute("SELECT 1 FROM experiments WHERE status='active'").fetchone():
                raise ValueError("calibration cannot be reverted during an active experiment")
            channel = payload["channel"]
            current = conn.execute("SELECT profile_id FROM active_calibrations WHERE channel=?", (channel,)).fetchone()
            if current is None:
                raise ValueError(f"channel {channel} has no active profile")
            prior_id = current["profile_id"]
            target = payload.get("profile_id")
            if "profile_id" not in payload:
                previous = conn.execute("""SELECT previous_profile_id FROM calibration_activation_events
                    WHERE channel=? AND profile_id=? AND previous_profile_id IS NOT NULL ORDER BY event_id DESC LIMIT 1""",
                    (channel, prior_id)).fetchone()
                target = previous["previous_profile_id"] if previous else None
            if target is None:
                conn.execute("DELETE FROM active_calibrations WHERE channel=?", (channel,))
            else:
                validation = conn.execute("SELECT validation_count,validation_pass_count FROM calibration_profile_channels WHERE profile_id=? AND channel=?", (target, channel)).fetchone()
                if validation is None:
                    raise ValueError("reversion profile has no fit for this channel")
                if validation["validation_count"] < 1 or validation["validation_pass_count"] < 1:
                    raise ValueError(f"channel {channel} has no passing independent validation point")
                conn.execute("UPDATE active_calibrations SET profile_id=?,activated_utc=? WHERE channel=?", (target, now, channel))
            details = {"channel": channel, "profile_id": target, "previous_profile_id": prior_id}
            conn.execute("""INSERT INTO calibration_activation_events
                (channel,profile_id,previous_profile_id,action,occurred_utc,command_id) VALUES (?,?,?,'revert',?,?)""",
                (channel, target, prior_id, now, command_id))
            self._event(conn, "calibration_reverted", details, command_id=command_id, occurred_utc=now)
            return details
        raise ValueError(f"unsupported command kind: {kind}")
