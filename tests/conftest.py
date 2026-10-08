from pathlib import Path
import pytest

from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


@pytest.fixture
def db_with_samples(tmp_path):
    db = Database(tmp_path / "logger.db")
    db.initialize()
    for second in (0, 1, 5):
        stamp = f"2026-09-30T01:00:{second:02d}Z"
        fault = "fault" if second == 1 else ""
        raw = None if fault else float(second)
        db.save_cycle("boot-1", [
            SensorReading("CH1", stamp, raw, None if fault else 100.0+second, fault),
            SensorReading("CH2", stamp, float(second+10), 110.0+second, ""),
        ])
    return db
