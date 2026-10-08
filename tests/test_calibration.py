from dataclasses import dataclass
from datetime import datetime, timezone
import math
import sqlite3

import pytest

from rtd_logger.calibration import CalibrationPoint, corrected_value, fit_linear
from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database


def points(channel="CH1", slope=1.02, offset=-0.4, temps=(10.0, 20.0, 30.0, 40.0), prefix="fit"):
    return [CalibrationPoint(channel, x, slope * x + offset, f"{prefix}-{i}")
            for i, x in enumerate(temps)]


def profile(db, *, slope=1.02, offset=-0.4, validation_offset=None):
    fit = points(slope=slope, offset=offset)
    valid_offset = offset if validation_offset is None else validation_offset
    validation = [CalibrationPoint("CH1", 35.0, slope * 35.0 + valid_offset, "validation-1")]
    return make_profile(db, fit, validation)


def saved_points(db, values, role):
    """Persist each requested test datum through a real immutable capture."""
    point_ids = []
    for point in values:
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        db.save_cycle("test-boot", [SensorReading(point.channel, stamp, point.original_c, 109.0, "")])
        capture = db.capture_latest([point.channel], max_age_s=60)
        point_ids.append(db.add_calibration_reference(capture.capture_id, point.channel,
                                                       point.reference_c, role=role))
    return point_ids


def make_profile(db, fit, validation, *, reference_metadata=None, channel_metadata=None,
                 exclusions=None, threshold=0.5):
    fit_ids = saved_points(db, fit, "fit")
    validation_ids = saved_points(db, validation, "validation")
    return db.create_calibration_profile(fit_ids, validation_ids,
        reference_metadata=reference_metadata or {"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
        channel_metadata=channel_metadata or {"CH1": {"channel_identity": "CH1 operator label",
            "probe_identity": "probe not recorded", "module_configuration": "MAX31865 not recorded",
            "wiring_configuration": "3-wire PT100"}}, exclusions=exclusions,
        acceptance_threshold_c=threshold)


def test_linear_fit_metrics_and_extrapolation():
    fit = fit_linear(points())
    assert fit.a == pytest.approx(1.02)
    assert fit.b == pytest.approx(-0.4)
    assert fit.rmse_c == pytest.approx(0.0, abs=1e-12)
    assert fit.max_abs_residual_c == pytest.approx(0.0, abs=1e-12)
    assert fit.residuals_c == pytest.approx((0, 0, 0, 0), abs=1e-12)
    assert (fit.min_c, fit.max_c) == (10.0, 40.0)
    value, extrapolated = corrected_value(45.0, fit)
    assert value == pytest.approx(45.5)
    assert extrapolated is True
    assert corrected_value(10.0, fit)[1] is False


def test_fit_rejects_insufficient_duplicate_mixed_and_invalid_values():
    with pytest.raises(ValueError, match="duplicate|three distinct"):
        fit_linear(points(temps=(10, 10, 20)))
    with pytest.raises(ValueError, match="one channel"):
        fit_linear(points()[:3] + [CalibrationPoint("CH2", 40, 40, "x")])
    for bad in (math.nan, math.inf, "bad"):
        with pytest.raises(ValueError):
            fit_linear([CalibrationPoint("CH1", x, x, str(i)) for i, x in enumerate((10, 20, 30))]
                       + [CalibrationPoint("CH1", 40, bad, "bad")])


def test_fit_skips_faulted_and_explicitly_excluded_points():
    @dataclass
    class Evidence:
        channel: str
        original_c: float
        reference_c: float
        capture_utc: str
        fault: str = ""
        excluded: bool = False
    fit = fit_linear([Evidence("CH1", 5, 200, "fault", fault="OPEN")]
                     + [Evidence("CH1", x, 2*x+3, str(x)) for x in (10, 20, 30, 40)]
                     + [Evidence("CH1", 25, -100, "excluded", excluded=True)])
    assert fit.a == pytest.approx(2)
    assert fit.b == pytest.approx(3)


def test_profile_independent_validation_exclusions_and_failed_activation(tmp_path):
    db = Database(tmp_path / "cal.db")
    db.initialize()
    fit_points = points(temps=(10, 20, 30, 40, 50))
    fit_points[-1] = CalibrationPoint("CH1", 50, -40, "fit-4")
    validation = [CalibrationPoint("CH1", 35, 35.3, "valid-1")]
    fit_ids = saved_points(db, fit_points, "fit")
    validation_ids = saved_points(db, validation, "validation")
    pid = db.create_calibration_profile(fit_ids, validation_ids,
        reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
        channel_metadata={"CH1": {"channel_identity": "CH1", "probe_identity": "probe 1",
            "module_configuration": "MAX31865 A", "wiring_configuration": "3-wire PT100"}},
        exclusions={"CH1": {fit_ids[4]: "reference entry was unstable"}})
    evidence = db.get_calibration_profile(pid)
    assert evidence["fit_points"]["CH1"][4]["excluded"] is True
    assert evidence["fit_points"]["CH1"][4]["exclusion_reason"] == "reference entry was unstable"
    assert evidence["fit_points"]["CH1"][0]["fit_residual_c"] is not None
    assert evidence["validation_results"]["CH1"]["points"][0]["point_id"] == validation_ids[0]
    assert evidence["channels"][0]["validation_pass_count"] == 1
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with db._connection() as conn:
            conn.execute("UPDATE calibration_profiles SET acceptance_threshold_c=9 WHERE profile_id=?", (pid,))

    failing = make_profile(db, points(), [CalibrationPoint("CH1", 35, 80, "other-validation")])
    with pytest.raises(ValueError, match="passing independent validation"):
        db.activate_calibration_profile(failing)
    passing = profile(db)
    db.activate_calibration_profile(passing)
    with pytest.raises(ValueError, match="passing independent validation"):
        db.revert_calibration_profile("CH1", failing)
    with pytest.raises(ValueError, match="saved calibration point IDs"):
        db.create_calibration_profile(points(), [CalibrationPoint("CH1", 35, 35, "fit-0")],
            reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"})
    with pytest.raises(ValueError, match="role='validation'"):
        db.create_calibration_profile(saved_points(db, points(), "fit"),
            saved_points(db, [CalibrationPoint("CH1", 35, 35, "v")], "fit"),
            reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"})
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("test-boot", [SensorReading("CH1", stamp, 35, 109, "")])
    shared_capture = db.capture_latest(["CH1"], max_age_s=60)
    same_capture_fit = db.add_calibration_reference(shared_capture.capture_id, "CH1", 35, role="fit")
    same_capture_validation = db.add_calibration_reference(shared_capture.capture_id, "CH1", 35, role="validation")
    with pytest.raises(ValueError, match="disjoint captures"):
        db.create_calibration_profile(saved_points(db, points(), "fit") + [same_capture_fit],
            [same_capture_validation],
            reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
            channel_metadata={"CH1": {"channel_identity": "CH1", "probe_identity": "probe",
                "module_configuration": "MAX31865", "wiring_configuration": "3-wire"}},
            exclusions={"CH1": {same_capture_fit: "too few distinct inputs"}})
    with pytest.raises(ValueError, match="metadata requires"):
        db.create_calibration_profile(saved_points(db, points(), "fit"),
            saved_points(db, [CalibrationPoint("CH1", 35, 35, "v")], "validation"),
            reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
            channel_metadata={"CH1": {"channel_identity": "CH1"}})


def test_capture_freezes_reference_to_latest_original_and_rejects_stale_fault(tmp_path):
    db = Database(tmp_path / "capture.db")
    db.initialize()
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("CH1", stamp, 23.5, 109.1, "")])
    capture = db.capture_latest(["CH1"], max_age_s=10)
    pid = db.add_calibration_reference(capture.capture_id, "CH1", 24.0)
    with db._connection() as conn:
        point = conn.execute("SELECT original_c,reference_c,capture_utc FROM calibration_points WHERE point_id=?",
                             (pid,)).fetchone()
    assert tuple(point) == (23.5, 24.0, stamp)
    assert capture.readings["CH1"]["window"][0]["temperature_raw_c"] == 23.5

    stale = datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("CH1", stale, 22.0, 108.0, "")])
    with pytest.raises(ValueError, match="stale"):
        db.capture_latest(["CH1"])
    db.save_cycle("boot", [SensorReading("CH1", stamp, None, None, "OPEN")])
    with pytest.raises(ValueError, match="stale|faulted"):
        db.capture_latest(["CH1"], max_age_s=10)


def test_fit_and_validation_cannot_reuse_the_same_measurement_sample(tmp_path):
    db = Database(tmp_path / "shared-sample.db")
    db.initialize()
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("CH1", stamp, 35.0, 109.0, "")])
    fit_capture = db.capture_latest(["CH1"], max_age_s=60)
    validation_capture = db.capture_latest(["CH1"], max_age_s=60)
    assert fit_capture.capture_id != validation_capture.capture_id
    fit_shared = db.add_calibration_reference(fit_capture.capture_id, "CH1", 35.0, role="fit")
    validation_shared = db.add_calibration_reference(validation_capture.capture_id, "CH1", 35.0,
                                                       role="validation")
    fit_ids = saved_points(db, points(temps=(10, 20, 30)), "fit") + [fit_shared]
    with pytest.raises(ValueError, match="distinct measurement samples"):
        db.create_calibration_profile(fit_ids, [validation_shared],
            reference_metadata={"model": "not recorded", "certificate": "not recorded", "uncertainty": "not recorded"},
            channel_metadata={"CH1": {"channel_identity": "CH1", "probe_identity": "probe",
                "module_configuration": "MAX31865", "wiring_configuration": "3-wire PT100"}})


def test_save_and_capture_reject_nonfinite_original_temperatures_and_resistance(tmp_path):
    db = Database(tmp_path / "nonfinite.db")
    db.initialize()
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with pytest.raises(ValueError, match="finite"):
        db.save_cycle("boot", [SensorReading("CH1", stamp, math.inf, 109.0, "")])
    with pytest.raises(ValueError, match="resistance must be finite"):
        db.save_cycle("boot", [SensorReading("CH1", stamp, 20.0, math.inf, "")])
    with db._connection() as conn:
        cycle = conn.execute("INSERT INTO sampling_cycles(boot_id,timestamp_utc) VALUES (?,?)",
                             ("boot", stamp)).lastrowid
        conn.execute("INSERT INTO readings(cycle_id,channel,timestamp_utc,temperature_raw_c,fault) VALUES (?,?,?,?,?)",
                     (cycle, "CH1", stamp, math.inf, ""))
    with pytest.raises(ValueError, match="nonfinite"):
        db.capture_latest(["CH1"], max_age_s=10)
    with db._connection() as conn:
        conn.execute("DELETE FROM readings")
        conn.execute("DELETE FROM sampling_cycles")
        cycle = conn.execute("INSERT INTO sampling_cycles(boot_id,timestamp_utc) VALUES (?,?)",
                             ("boot", stamp)).lastrowid
        conn.execute("""INSERT INTO readings(cycle_id,channel,timestamp_utc,temperature_raw_c,
            resistance_ohm,fault) VALUES (?,?,?,?,?,?)""", (cycle, "CH1", stamp, 23.0, math.inf, ""))
    with pytest.raises(ValueError, match="nonfinite resistance"):
        db.capture_latest(["CH1"], max_age_s=10)


def test_activation_blocked_during_experiment_and_future_only_profile_application(tmp_path):
    db = Database(tmp_path / "apply.db")
    db.initialize()
    old_stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("CH1", old_stamp, 20, 108, "")])
    first = profile(db)
    db.start_experiment("run", "start-run")
    with pytest.raises(ValueError, match="active experiment"):
        db.activate_calibration_profile(first)
    db.stop_experiment("stop-run")
    db.activate_calibration_profile(first)
    old = sqlite3.connect(db.path).execute("SELECT temperature_corrected_c FROM readings").fetchone()
    assert old == (None,)
    second = profile(db, slope=1.0, offset=2.0)
    db.activate_calibration_profile(second)
    assert db.revert_calibration_profile("CH1") == first
    later_stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("CH1", later_stamp, 25, 110, "")])
    row = sqlite3.connect(db.path).execute("""SELECT temperature_raw_c,temperature_corrected_c,
        calibration_profile_id,calibration_extrapolated FROM readings ORDER BY sample_id DESC LIMIT 1""").fetchone()
    assert row == (25.0, pytest.approx(25.1), first, 0)
