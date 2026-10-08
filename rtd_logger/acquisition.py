"""Continuous acquisition process. This module is the sole owner of sensor factories."""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import logging
from pathlib import Path
import time
import uuid

from .sensor import SensorReading
from .storage import Database

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return f"unknown-boot-{uuid.uuid4()}"


class AcquisitionAlreadyRunning(RuntimeError):
    pass


def run_acquisition(database_path, sensor_factory, stop_event, *, interval_s: float = 1.0) -> None:
    """Acquire and durably store cycles until ``stop_event`` is set.

    ``sensor_factory`` is a zero-argument callable returning an iterable of sensor
    objects. Each sensor has ``name`` and ``read() -> (temperature, resistance, fault)``.
    """
    db = Database(database_path)
    db.initialize()
    lock_path = f"{database_path}.acquisition.lock"
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "a+")
    lock_acquired = False
    sensors = []
    run_id = None
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_acquired = True
        except BlockingIOError as exc:
            raise AcquisitionAlreadyRunning(f"acquisition lock is held: {lock_path}") from exc
        try:
            for sensor in sensor_factory():
                sensors.append(sensor)
            boot_id = _boot_id()
            run_id = str(uuid.uuid4())
            db.start_run(run_id, boot_id)
            deadline = time.monotonic()
            while not stop_event.is_set():
                readings = []
                for sensor in sensors:
                    timestamp = _utc_now()
                    try:
                        temperature, resistance, fault = sensor.read()
                    except Exception as exc:
                        temperature, resistance = None, None
                        fault = f"READ ERROR: {type(exc).__name__}: {exc}"
                    check_ic = getattr(sensor, "check_ic", None)
                    try:
                        ic_status = check_ic() if callable(check_ic) else "UNKNOWN"
                    except Exception:
                        ic_status = "BUS ERROR"
                    readings.append(SensorReading(str(sensor.name), timestamp, temperature, resistance, fault or "", ic_status))
                try:
                    db.save_cycle(boot_id, readings, run_id=run_id)
                except Exception:
                    # Keep sensor acquisition alive during transient storage faults;
                    # Database.health() exposes saved errors and stale heartbeats.
                    logger.exception("failed to save acquisition cycle; readings were not persisted")
                else:
                    try:
                        db.process_commands()
                    except Exception:
                        logger.exception("failed to drain acquisition commands")
                deadline += interval_s
                delay = max(0.0, deadline - time.monotonic())
                if stop_event.wait(delay):
                    break
        finally:
            try:
                if run_id is not None:
                    db.stop_run(run_id)
            finally:
                _close_sensors(sensors)
    finally:
        try:
            if lock_acquired:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


def _close_sensors(sensors) -> None:
    for sensor in sensors:
        close = getattr(sensor, "close", None)
        if close:
            try:
                close()
            except Exception:
                logger.exception("failed to close sensor %s", getattr(sensor, "name", "unknown"))
