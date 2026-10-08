"""Web interface tests; optional Dash tests skip with an explicit dependency reason."""
import importlib.util
import subprocess
import sys

import pytest

from rtd_logger.commands import CommandState
from rtd_logger.storage import Database
from rtd_logger.sensor import SensorReading


def test_web_import_is_hardware_lazy():
    code = "import sys; import rtd_logger.web; assert 'lgpio' not in sys.modules; assert 'spidev' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_calibration_view_helpers_preserve_capture_review_and_channel_identity():
    from rtd_logger.web import CONFIGURED_CHANNELS, _capture_review, _channel_metadata, _evidence_labels
    readings = {"T01": {"original_c": 24.0, "timestamp_utc": "2026-09-30T01:00:00Z", "age_s": 1.25, "fault": "",
                         "window": [{"temperature_raw_c": 23.8, "fault": ""}, {"temperature_raw_c": 24.0, "fault": ""}]},
                "T02": {"original_c": None, "age_s": 0.5, "fault": "NOT FOUND", "window": []}}
    review = _capture_review(readings)
    assert review["T01"]["age_s"] == 1.25
    assert review["T01"]["spread_c"] == pytest.approx(0.2)
    assert review["T01"]["drift_c"] == pytest.approx(0.2)
    assert review["T02"]["fault"] == "NOT FOUND"
    meta = _channel_metadata(["T01", "T02"], ["probe-a", "probe-b"], ["module-a", "module-b"], ["wire-a", "wire-b"])
    assert len(CONFIGURED_CHANNELS) == 16
    assert _evidence_labels({"fit": ["fit-id"], "validation": ["val-id"]}) == [("fit", "fit-id"), ("validation", "val-id")]
    assert meta["T02"] == {"channel_identity": "T02", "probe_identity": "probe-b",
                           "module_configuration": "module-b", "wiring_configuration": "wire-b"}


def test_frozen_capture_evidence_helper_attaches_reference_to_capture(tmp_path):
    from datetime import datetime, timezone
    from rtd_logger.web import _attach_reference
    db = Database(tmp_path / "capture-flow.db")
    db.initialize()
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    db.save_cycle("boot", [SensorReading("T01", stamp, 20.0, 107.8, ""), SensorReading("T02", stamp, 21.0, 108.2, "")])
    capture = db.capture_latest(["T01", "T02"])
    points, saved = _attach_reference(db, {"capture_id": capture.capture_id, "channels": ["T01", "T02"]}, 20.5, "validation")
    assert points["validation"] == saved
    with db._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calibration_points WHERE capture_id=? AND role='validation'", (capture.capture_id,)).fetchone()[0] == 2
        assert {row[0] for row in conn.execute("SELECT original_c FROM calibration_points WHERE capture_id=?", (capture.capture_id,))} == {20.0, 21.0}


def test_live_latest_saved_table_rows_are_available_without_dash(db_with_samples):
    from rtd_logger.web import _latest_readings
    rows = _latest_readings(db_with_samples)
    assert [row["channel"] for row in rows] == ["CH1", "CH2"]
    assert rows[0]["temperature_raw_c"] == 5.0
    assert rows[1]["fault"] == ""
    assert rows[0]["ic_status"] == "UNKNOWN"


@pytest.mark.parametrize(("reading", "expected"), [
    ({"ic_status": "IC OK", "resistance_ohm": None, "fault": "NOT FOUND"}, "NOT FOUND"),
    ({"ic_status": "IC OK", "resistance_ohm": 109.7, "fault": ""}, "electrically plausible (advisory)"),
    ({"ic_status": "IC OK", "resistance_ohm": 3.0, "fault": ""}, "outside expected PT100 range"),
    ({"ic_status": "IC OK", "resistance_ohm": None, "fault": "FAULT 0x08 FORCE open"}, "FAULT 0x08 FORCE open"),
    ({"ic_status": "CHECK FAILED", "resistance_ohm": 109.7, "fault": ""}, "cannot assess RTD input"),
    ({"ic_status": "BUS ERROR", "resistance_ohm": None, "fault": ""}, "cannot assess RTD input"),
])
def test_rtd_input_classification_is_advisory(reading, expected):
    from rtd_logger.hardware_status import classify_rtd_input
    assert classify_rtd_input(reading).startswith(expected)


def test_live_and_history_choice_provider_includes_configured_and_saved_channels(db_with_samples):
    from rtd_logger.web import CONFIGURED_CHANNELS, _available_channels
    values = {option["value"] for option in _available_channels(db_with_samples)}
    assert set(CONFIGURED_CHANNELS) <= values
    assert {"CH1", "CH2"} <= values


def test_calibration_commands_validate_types_and_apply_on_acquisition_owner(tmp_path):
    from rtd_logger.commands import validate_command
    db = Database(tmp_path / "cal-command.db")
    db.initialize()
    with pytest.raises(ValueError):
        validate_command("activate_calibration", {"profile_id": "p", "channels": "T01"})
    with db._connection() as conn:
        conn.execute("INSERT INTO calibration_profiles VALUES (?,?,?,?,?,?,?)", ("p1", "2026-09-30T00:00:00Z", "{}", "{}", 0.5, "{}", "{}"))
        conn.execute("INSERT INTO calibration_profile_channels VALUES (?,?,?,?,?,?,?,?,?,?)", ("p1", "T01", 1.0, 0.0, 0.0, 0.0, 0.0, 50.0, 1, 1))
    db.enqueue_command("activate_calibration", {"profile_id": "p1", "channels": ["T01"]}, "activate-1")
    assert db.get_command("activate-1").state is CommandState.PENDING
    db.process_commands()
    assert db.get_command("activate-1").state is CommandState.SUCCEEDED
    with db._connection() as conn:
        assert conn.execute("SELECT profile_id FROM active_calibrations WHERE channel='T01'").fetchone()[0] == "p1"
        assert conn.execute("SELECT COUNT(*) FROM calibration_activation_events WHERE command_id='activate-1'").fetchone()[0] == 1
    db.enqueue_command("revert_calibration", {"channel": "T01"}, "revert-1")
    db.process_commands()
    assert db.get_command("revert-1").state is CommandState.SUCCEEDED
    with db._connection() as conn:
        assert conn.execute("SELECT 1 FROM active_calibrations WHERE channel='T01'").fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM calibration_activation_events WHERE command_id='revert-1'").fetchone()[0] == 1


def test_multi_channel_activation_prevalidates_every_channel_before_mutating(tmp_path):
    db = Database(tmp_path / "activation-atomicity.db")
    db.initialize()
    with db._connection() as conn:
        conn.execute("INSERT INTO calibration_profiles VALUES (?,?,?,?,?,?,?)", ("p2", "2026-09-30T00:00:00Z", "{}", "{}", 0.5, "{}", "{}"))
        conn.execute("INSERT INTO calibration_profile_channels VALUES (?,?,?,?,?,?,?,?,?,?)", ("p2", "T01", 1.0, 0.0, 0.0, 0.0, 0.0, 50.0, 1, 1))
        conn.execute("INSERT INTO calibration_profile_channels VALUES (?,?,?,?,?,?,?,?,?,?)", ("p2", "T02", 1.0, 0.0, 0.0, 0.0, 0.0, 50.0, 0, 0))
    db.enqueue_command("activate_calibration", {"profile_id": "p2", "channels": ["T01", "T02"]}, "activate-partial-risk")
    db.process_commands()
    assert db.get_command("activate-partial-risk").state is CommandState.FAILED
    with db._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM active_calibrations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM calibration_activation_events WHERE command_id='activate-partial-risk'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE command_id='activate-partial-risk' AND event_type='calibration_activated'").fetchone()[0] == 0


def test_missing_dash_has_actionable_error(tmp_path, monkeypatch):
    if importlib.util.find_spec("dash") is not None:
        pytest.skip("Dash is installed, so the missing-dependency branch cannot be exercised")
    from rtd_logger.web import create_app
    with pytest.raises(RuntimeError, match="requires Dash and Plotly"):
        create_app(tmp_path / "db.sqlite")


def test_hardware_tab_is_available_and_does_not_import_hardware(web_app):
    import sys
    app, _db = web_app
    assert "lgpio" not in sys.modules
    assert "spidev" not in sys.modules
    layout = app.layout
    tabs = layout.children[1].children
    assert any(tab.value == "hardware" for tab in tabs)


def test_hardware_rows_include_all_channels_and_mark_old_data_stale():
    from rtd_logger.web import CONFIGURED_CHANNELS, _hardware_rows
    latest = [{"channel": "T01", "ic_status": "IC OK", "timestamp_utc": "now",
               "resistance_ohm": None, "fault": "NOT FOUND"}]
    rows = _hardware_rows(latest, stale=True)
    assert [row["channel"] for row in rows] == list(CONFIGURED_CHANNELS)
    assert rows[0]["ic_status"] == "STALE · IC OK"
    assert rows[1]["ic_status"] == "STALE · UNKNOWN"
    assert rows[1]["timestamp_utc"] == "—"


@pytest.fixture
def web_app(tmp_path):
    if importlib.util.find_spec("dash") is None or importlib.util.find_spec("plotly") is None:
        pytest.skip("Dash and Plotly optional dependencies are not installed; install requirements.txt to exercise Flask routes")
    from rtd_logger.web import create_app
    db = Database(tmp_path / "db.sqlite")
    db.initialize()
    return create_app(db.path), db


def test_health_origin_and_control_ack_are_acquisition_owned(web_app, monkeypatch):
    app, db = web_app
    monkeypatch.setattr("rtd_logger.web.clock_is_synchronized", lambda: False)
    client = app.server.test_client()
    health = client.get("/healthz")
    assert health.status_code == 503
    assert health.get_json()["status"] == "degraded"
    assert health.get_json()["acquisition_stale"] is True
    assert health.get_json()["storage_write_failed"] is False
    assert health.get_json()["clock_unverified"] is True
    rejected = client.post("/api/commands", json={"kind": "start_experiment", "payload": {"name": "run"}},
                           headers={"Host": "logger.local", "Origin": "http://evil.local"})
    assert rejected.status_code == 403
    accepted = client.post("/api/commands", json={"kind": "start_experiment", "payload": {"name": "run"}},
                           headers={"Host": "logger.local", "Origin": "http://logger.local"})
    assert accepted.status_code == 202
    command = db.get_command(accepted.get_json()["command_id"])
    assert command.state is CommandState.PENDING
    assert db._connection
    assert client.get("/api/commands/" + command.command_id).get_json()["state"] == "pending"


def test_history_csv_route_uses_exact_range_and_streams(web_app):
    app, _db = web_app
    client = app.server.test_client()
    bad = client.get("/api/history.csv?start=2026-09-30T12:00&end=2026-09-30T11:00")
    assert bad.status_code == 400
    empty = client.get("/api/history.csv?start=2026-09-30T12:00&end=2026-09-30T13:00&channel=CH1")
    assert empty.status_code == 200
    assert "timestamp_utc" in empty.get_data(as_text=True)


def test_storage_clear_requires_typed_confirmation_and_enqueues(web_app):
    app, db = web_app
    client = app.server.test_client()
    preview = client.post("/api/storage/preview", json={})
    assert preview.status_code == 200
    token = preview.get_json()["preview_token"]
    bad = client.post("/api/storage/clear", json={"preview_token": token, "confirmation": "delete"})
    assert bad.status_code == 400
    good = client.post("/api/storage/clear", json={"preview_token": token, "confirmation": "DELETE"})
    assert good.status_code == 202
    command = db.get_command(good.get_json()["command_id"])
    assert command.state is CommandState.PENDING


def _add_deletion_rows(db, count=501):
    for second in range(count):
        db.save_cycle("boot-1", [SensorReading("CH3", f"2026-09-30T02:{second // 60:02d}:{second % 60:02d}Z", 20.0, 100.0, "")])


def test_clear_logs_processes_one_maintenance_batch_per_command_cycle(db_with_samples):
    db = db_with_samples
    _add_deletion_rows(db)
    preview = __import__("rtd_logger.retention", fromlist=["preview_delete"]).preview_delete(db)
    command_id = db.enqueue_command("clear_logs", {"preview_token": preview["preview_token"], "confirmation": "DELETE"}, "clear-once")
    first = db.process_commands()
    assert len(first) == 1
    command = db.get_command(command_id)
    assert command.state is CommandState.PENDING
    with pytest.raises(ValueError, match="deletion is in progress"):
        from rtd_logger.exports import export_csv
        export_csv(db, "2026-09-30T00:00", "2026-10-01T00:00")
    # A second command-owner call advances a second bounded batch; completion is
    # acknowledged only after the final batch, never at enqueue time.
    while command.state is CommandState.PENDING:
        db.process_commands()
        command = db.get_command(command_id)
    assert command.state is CommandState.SUCCEEDED


def test_expired_partial_cleanup_releases_lease_and_audits(db_with_samples):
    from rtd_logger.retention import preview_delete
    db = db_with_samples
    _add_deletion_rows(db)
    preview = preview_delete(db)
    command_id = db.enqueue_command("clear_logs", {"preview_token": preview["preview_token"], "confirmation": "DELETE"}, "clear-interrupted")
    db.process_commands()
    with db._connection() as conn:
        db._expire_pending(conn, "service restarted")
        lease = conn.execute("SELECT 1 FROM maintenance_leases WHERE lease_id=?", ("web-clear:" + preview["preview_token"],)).fetchone()
        event = conn.execute("SELECT 1 FROM events WHERE event_type='command_expired' AND command_id=?", (command_id,)).fetchone()
    assert lease is None
    assert event is not None


def test_failed_incremental_cleanup_marks_job_failed_audits_and_releases_lease(db_with_samples):
    from rtd_logger.retention import preview_delete
    db = db_with_samples
    _add_deletion_rows(db)
    preview = preview_delete(db)
    command_id = db.enqueue_command("clear_logs", {"preview_token": preview["preview_token"], "confirmation": "DELETE"}, "clear-fails")
    db.process_commands()
    assert db.get_command(command_id).state is CommandState.PENDING
    # Simulate an export lease appearing between acquisition-owned batches.
    from rtd_logger.history import _stamp
    from datetime import datetime, timedelta, timezone
    with db._connection() as conn:
        conn.execute("INSERT INTO export_leases VALUES ('racing-export','2026-09-30T00:00:00Z','2026-10-01T00:00:00Z',9999,?)",
                     (_stamp(datetime.now(timezone.utc) + timedelta(hours=1)),))
    db.process_commands()
    command = db.get_command(command_id)
    assert command.state is CommandState.FAILED
    assert command.result["deleted_rows"] == 500
    with db._connection() as conn:
        job = conn.execute("SELECT deleted_rows,status FROM deletion_jobs WHERE preview_token=?", (preview["preview_token"],)).fetchone()
        lease = conn.execute("SELECT 1 FROM maintenance_leases WHERE lease_id=?", ("web-clear:" + preview["preview_token"],)).fetchone()
        event = conn.execute("SELECT details_json FROM events WHERE event_type='history_deletion_failed' ORDER BY event_id DESC LIMIT 1").fetchone()
    assert tuple(job) == (500, "failed")
    assert lease is None
    assert '"deleted_rows":500' in event["details_json"]


def _ui_callback(app, output_id, inputs, states=(), changed=None):
    key, spec = next((key, spec) for key, spec in app.callback_map.items() if output_id in key)
    outputs = spec['output']
    output_specs = [{"id": out.component_id, "property": out.component_property} for out in outputs]
    response = app.server.test_client().post('/_dash-update-component', json={
        'output': key, 'outputs': output_specs,
        'inputs': [{'id': i, 'property': prop, 'value': value} for i, prop, value in inputs],
        'state': [{'id': i, 'property': prop, 'value': value} for i, prop, value in states],
        'changedPropIds': [changed or f'{inputs[0][0]}.{inputs[0][1]}'],
    })
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()['response']


def test_history_shortcut_displays_download_range_and_invalid_range_disables_csv(web_app):
    from datetime import datetime
    from urllib.parse import urlsplit, parse_qs
    app, _db = web_app
    inputs = [('history-plot', 'n_clicks', 0), ('range-today', 'n_clicks', 0),
              ('range-hour', 'n_clicks', 1), ('range-day', 'n_clicks', 0)]
    states = [('history-start', 'value', None), ('history-end', 'value', None),
              ('history-channels', 'value', []), ('history-mode', 'value', 'both')]
    result = _ui_callback(app, 'history-message', inputs, states, 'range-hour.n_clicks')
    query = parse_qs(urlsplit(result['csv-link']['href']).query)
    for field, param in [('history-start', 'start'), ('history-end', 'end')]:
        assert result[field]['value'] == datetime.fromisoformat(query[param][0]).strftime('%Y-%m-%dT%H:%M')
    assert result['csv-link']['aria-disabled'] == 'false'
    states[0] = ('history-start', 'value', '2026-10-01T12:00')
    states[1] = ('history-end', 'value', '2026-10-01T11:00')
    invalid = _ui_callback(app, 'history-message', inputs, states, 'history-plot.n_clicks')
    assert invalid['csv-link'] == {'href': '#', 'aria-disabled': 'true'}
    assert 'History error' in invalid['history-message']['children']


def test_live_filter_applies_to_saved_table_and_empty_graph_explains_missing_data(web_app):
    import json
    app, db = web_app
    db.save_cycle('boot', [SensorReading('T01', '2026-09-30T01:00:00Z', 24.12345, 109.1, ''),
                           SensorReading('T02', '2026-09-30T01:00:00Z', 25.0, 110.0, '')])
    result = _ui_callback(app, 'live-health', [('live-refresh', 'n_intervals', 1),
        ('live-channels', 'value', ['T01']), ('live-mode', 'value', 'both')])
    table = json.dumps(result['live-table'])
    assert 'T01' in table and 'T02' not in table
    assert '24.12' in table and '24.12345' not in table
    assert result['live-graph']['figure']['layout']['annotations']
    assert 'No active experiment' in result['active-experiment']['children']


def test_dashboard_asset_and_every_tab_render_without_hardware(web_app):
    app, _db = web_app
    render = app.callback_map['page.children']['callback'].__wrapped__
    for tab in ('live', 'history', 'calibration', 'storage', 'hardware', 'guide'):
        assert render(tab) is not None
    client = app.server.test_client()
    assert client.get('/assets/dashboard.css').status_code == 200
    assert 'width=device-width' in client.get('/').get_data(as_text=True)


def test_live_plot_handles_many_faults_and_preserves_gaps(web_app):
    from datetime import datetime, timedelta, timezone
    app, db = web_app
    now = datetime.now(timezone.utc)
    def sample(offset, temperature, fault=''):
        return SensorReading('T01', (now - timedelta(seconds=offset)).isoformat(), temperature, 109.0 if temperature else None, fault)
    readings = [sample(300, 24.0),
        *[sample(299 - index / 10, None, 'NOT FOUND') for index in range(2100)],
        sample(80, 25.0), sample(79, 25.1)]
    with db._connection() as conn:
        for reading in readings:
            cycle_id = conn.execute("INSERT INTO sampling_cycles(boot_id,timestamp_utc) VALUES (?,?)",
                ('boot', reading.timestamp_utc)).lastrowid
            conn.execute("INSERT INTO readings(cycle_id,channel,timestamp_utc,temperature_raw_c,fault) VALUES (?,?,?,?,?)",
                (cycle_id, reading.channel, reading.timestamp_utc.replace('+00:00', 'Z'), reading.temperature_raw_c, reading.fault))
    result = _ui_callback(app, 'live-health', [('live-refresh', 'n_intervals', 1),
        ('live-channels', 'value', ['T01']), ('live-mode', 'value', 'original')])
    traces = result['live-graph']['figure']['data']
    assert len(traces) == 1
    assert traces[0]['connectgaps'] is False
    assert traces[0]['y'][0] == 24.0 and traces[0]['y'][-1] == 25.1
    assert None in traces[0]['y']
    assert 'history unavailable' not in str(result['live-health'])


def test_live_window_is_bounded_and_retains_newest_samples(web_app):
    from rtd_logger.web import _live_readings
    from datetime import datetime, timedelta, timezone
    app, db = web_app
    now = datetime.now(timezone.utc)
    for i in range(10, 0, -1):
        db.save_cycle('boot', [SensorReading('T01', (now - timedelta(seconds=i)).isoformat(), float(i), 100.0, '')])
    rows, capped = _live_readings(db, now-timedelta(minutes=10), now, limit=3)
    assert capped is True
    assert [row['temperature_raw_c'] for row in rows] == [3.0, 2.0, 1.0]
