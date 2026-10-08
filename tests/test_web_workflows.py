"""Exercise every web callback through Dash HTTP with isolated SQLite data."""
import ast
import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from rtd_logger.sensor import SensorReading
from rtd_logger.storage import Database
from rtd_logger.web import create_app


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setattr('rtd_logger.web.clock_is_synchronized', lambda: True)
    path = tmp_path / 'web-workflows.sqlite3'
    app = create_app(path)
    db = Database(path)
    return app, db


def call(ui, target, values, changed=None):
    app, _ = ui
    key, spec = next((key, spec) for key, spec in app.callback_map.items() if target in key)
    outputs = spec['output']
    def out(item):
        return {'id': item.component_id, 'property': item.component_property}
    def args(entries):
        return [{**item, 'value': values.get(item['id'] + '.' + item['property'])} for item in entries]
    response = app.server.test_client().post('/_dash-update-component', json={
        'output': key, 'outputs': [out(item) for item in outputs] if isinstance(outputs, list) else out(outputs),
        'inputs': args(spec['inputs']), 'state': args(spec['state']),
        'changedPropIds': [changed or spec['inputs'][0]['id'] + '.' + spec['inputs'][0]['property']],
    })
    assert response.status_code in (200, 204), response.get_data(as_text=True)
    return response.get_json()['response'] if response.status_code == 200 else {}


def save(db, temperature=25.0, *, stamp=None, channel='T01', fault='', ic_status='IC OK'):
    db.save_cycle('test-boot', [SensorReading(channel, stamp or datetime.now(timezone.utc).isoformat(),
        temperature, 109.0 if temperature is not None else None, fault, ic_status)])


@pytest.mark.parametrize('tab', ['live', 'history', 'calibration', 'storage', 'hardware', 'guide'])
def test_all_tabs_are_served_by_dash(ui, tab):
    result = call(ui, 'page.children', {'tabs.value': tab})
    assert result['page']['children']['type'] == 'Div'
    assert tab.capitalize() in json.dumps(result) or tab == 'live'


def test_experiment_buttons_validation_pending_acknowledgement_and_live_state(ui):
    app, db = ui
    save(db)
    values = {'start-experiment.n_clicks': 1, 'stop-experiment.n_clicks': 0,
              'refresh.n_intervals': 0, 'experiment-name.value': '', 'experiment-command-state.children': None}
    invalid = call(ui, 'experiment-command-state.children', values)
    assert 'Failed' in invalid['experiment-command-state']['children']
    values['experiment-name.value'] = 'Web test run'
    queued = call(ui, 'experiment-command-state.children', values)['experiment-command-state']['children']
    assert 'Pending' in queued
    values['experiment-command-state.children'] = queued
    assert call(ui, 'experiment-command-state.children', values, 'refresh.n_intervals')['experiment-command-state']['children'] == queued
    db.process_commands()
    ack = call(ui, 'experiment-command-state.children', values, 'refresh.n_intervals')
    assert 'Experiment started' in ack['experiment-command-state']['children']
    live = call(ui, 'live-health.children', {'live-refresh.n_intervals': 1, 'live-channels.value': [], 'live-mode.value': 'original'})
    assert 'Web test run' in live['active-experiment']['children']
    save(db, 26.0)
    values['stop-experiment.n_clicks'] = 1
    queued = call(ui, 'experiment-command-state.children', values, 'stop-experiment.n_clicks')['experiment-command-state']['children']
    values['experiment-command-state.children'] = queued
    db.process_commands()
    ack = call(ui, 'experiment-command-state.children', values, 'refresh.n_intervals')
    assert 'Experiment ended' in ack['experiment-command-state']['children']
    save(db, 27.0)
    with db._connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM readings').fetchone()[0] == 3
        assert conn.execute('SELECT status FROM experiments').fetchone()[0] == 'completed'


@pytest.mark.parametrize('preset', ['range-today', 'range-hour', 'range-day'])
@pytest.mark.parametrize('mode', ['original', 'corrected', 'both'])
def test_history_presets_modes_channel_filter_and_download(ui, preset, mode):
    app, db = ui
    now = datetime.now(timezone.utc)
    save(db, stamp=(now-timedelta(seconds=90)).isoformat())
    save(db, 26.0, channel='T02', stamp=(now-timedelta(seconds=80)).isoformat())
    result = call(ui, 'history-message.children', {
        'history-plot.n_clicks': 0, 'range-today.n_clicks': 1, 'range-hour.n_clicks': 1, 'range-day.n_clicks': 1,
        'history-channels.value': ['T01'], 'history-mode.value': mode}, preset+'.n_clicks')
    assert result['csv-link']['aria-disabled'] == 'false'
    assert not result['history-message']['children'].startswith('History error')
    assert all(trace['name'].startswith('T01 ') for trace in result['history-graph']['figure']['data'])
    response = app.server.test_client().get(result['csv-link']['href'])
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
    assert len(rows) == 1 and rows[0]['channel'] == 'T01'


def test_calibration_full_workflow_capture_fit_validate_review_activate_revert(ui):
    app, db = ui
    missing = call(ui, 'capture-result.children', {'mark-capture.n_clicks': 1, 'cal-channels.value': []})
    assert 'Capture rejected' in missing['capture-result']['children']
    no_capture = call(ui, 'cal-status.children', {'save-reference.n_clicks': 1, 'capture-data.data': None,
        'reference-c.value': 20, 'cal-role.value': 'fit', 'cal-evidence.data': {}})
    assert 'Reference not saved' in no_capture['cal-status']['children']
    evidence = {}
    for temp, role in [(20, 'fit'), (30, 'fit'), (40, 'fit'), (35, 'validation')]:
        save(db, temp)
        capture = call(ui, 'capture-result.children', {'mark-capture.n_clicks': 1, 'cal-channels.value': ['T01']})['capture-data']['data']
        # New readings after capture must not alter the frozen calibration value.
        save(db, temp + 1)
        result = call(ui, 'cal-status.children', {'save-reference.n_clicks': 1, 'capture-data.data': capture,
            'reference-c.value': temp+.25, 'cal-role.value': role, 'cal-evidence.data': evidence})
        evidence = result['cal-evidence']['data']
    values = {'create-profile.n_clicks': 1, 'cal-evidence.data': evidence, 'cal-channels.value': ['T01'],
        'external-model.value': 'Web test reference', 'external-certificate.value': 'not recorded', 'reference-uncertainty.value': '0.1'}
    spec = next(spec for key, spec in app.callback_map.items() if 'profile-review.children' in key)
    for item in spec['state']:
        if item['id'].startswith('{'):
            values[item['id']+'.value'] = ['Test identity'] * 16
    result = call(ui, 'profile-review.children', values)
    assert 'Profile rejected' not in result['profile-review']['children']
    profile_id = result['profile-id']['value']
    profile = db.get_calibration_profile(profile_id)
    assert profile['channels'][0]['validation_pass_count'] == 1
    choices = call(ui, 'profile-id.options', {'refresh.n_intervals': 1})
    assert profile_id in [option['value'] for option in choices['profile-id']['options']]
    values = {'activate-profile.n_clicks': 1, 'revert-profile.n_clicks': 0, 'refresh.n_intervals': 1,
        'profile-id.value': profile_id, 'profile-channel.value': 'T01', 'cal-confirm.value': 'wrong', 'profile-status.children': None}
    invalid = call(ui, 'profile-status.children', values)
    assert 'type ACTIVATE' in invalid['profile-status']['children']
    values['cal-confirm.value'] = 'ACTIVATE'
    queued = call(ui, 'profile-status.children', values)['profile-status']['children']
    assert 'pending' in queued
    values['profile-status.children'] = queued
    db.process_commands()
    assert 'succeeded' in call(ui, 'profile-status.children', values, 'refresh.n_intervals')['profile-status']['children']
    save(db, 32)
    for mode, count in [('original', 1), ('corrected', 1), ('both', 2)]:
        live = call(ui, 'live-health.children', {'live-refresh.n_intervals': 1, 'live-channels.value': ['T01'], 'live-mode.value': mode})
        assert len(live['live-graph']['figure']['data']) == count
    with db._connection() as conn:
        assert conn.execute('SELECT temperature_corrected_c FROM readings ORDER BY sample_id DESC LIMIT 1').fetchone()[0] == pytest.approx(32.25)
    values['cal-confirm.value'] = 'REVERT'
    queued = call(ui, 'profile-status.children', values, 'revert-profile.n_clicks')['profile-status']['children']
    values['profile-status.children'] = queued
    db.process_commands()
    assert 'succeeded' in call(ui, 'profile-status.children', values, 'refresh.n_intervals')['profile-status']['children']
    save(db, 32)
    with db._connection() as conn:
        assert conn.execute('SELECT temperature_corrected_c FROM readings ORDER BY sample_id DESC LIMIT 1').fetchone()[0] is None


def test_storage_preview_confirm_cleanup_poll_and_continue_recording(ui):
    app, db = ui
    now = datetime.now(timezone.utc)
    save(db, stamp=(now-timedelta(days=2)).isoformat())
    save(db, stamp=(now-timedelta(days=1)).isoformat())
    save(db)
    storage = call(ui, 'storage-state.children', {'refresh.n_intervals': 1})
    assert 'Free' in storage['storage-state']['children']
    cutoff = (now-timedelta(hours=12)).isoformat().replace('+00:00', 'Z')
    preview = call(ui, 'delete-preview.children', {'preview-clear.n_clicks': 1, 'delete-cutoff.value': cutoff})['delete-preview']['children']
    assert ast.literal_eval(preview)['row_count'] == 2
    values = {'confirm-clear.n_clicks': 1, 'refresh.n_intervals': 1, 'delete-preview.children': preview,
              'delete-confirm.value': 'delete', 'delete-state.children': None}
    assert 'Clear not queued' in call(ui, 'delete-state.children', values)['delete-state']['children']
    values['delete-confirm.value'] = 'DELETE'
    queued = call(ui, 'delete-state.children', values)['delete-state']['children']
    assert 'queued' in queued
    values['delete-state.children'] = queued
    db.process_commands()
    result = call(ui, 'delete-state.children', values, 'refresh.n_intervals')
    assert 'succeeded' in result['delete-state']['children']
    save(db, 28)
    with db._connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM readings').fetchone()[0] == 2


def test_hardware_status_faults_staleness_health_and_guides(ui):
    app, db = ui
    save(db)
    save(db, None, channel='T02', fault='NOT FOUND', ic_status='BUS ERROR')
    result = call(ui, 'hardware-health.children', {'tabs.value': 'hardware', 'refresh.n_intervals': 1})
    text = json.dumps(result)
    assert 'IC OK' in text and 'BUS ERROR' in text and 'NOT FOUND' in text and 'UNKNOWN' in text
    client = app.server.test_client()
    assert client.get('/healthz').status_code == 200
    assert client.get('/WIRING.md').status_code == 200
    assert call(ui, 'hardware-health.children', {'tabs.value': 'live', 'refresh.n_intervals': 1}) == {}
    with db._connection() as conn:
        conn.execute("UPDATE storage_health SET heartbeat_utc='2000-01-01T00:00:00Z'")
    stale = call(ui, 'hardware-health.children', {'tabs.value': 'hardware', 'refresh.n_intervals': 1})
    assert 'STALE' in stale['hardware-health']['children']
    assert client.get('/healthz').status_code == 503
    for target in ['live-channels.options', 'history-channels.options']:
        choices = call(ui, target, {'refresh.n_intervals': 1})
        assert len(next(iter(choices.values()))['options']) == 16


@pytest.mark.parametrize('url,payload', [('/api/commands', None), ('/api/commands', {'kind': 'unknown'}),
    ('/api/storage/preview', {'unexpected': True}), ('/api/storage/clear', {})])
def test_api_rejects_invalid_payloads(ui, url, payload):
    app, db = ui
    response = app.server.test_client().post(url, json=payload)
    assert response.status_code == 400


def test_unknown_cleanup_preview_is_rejected_by_acquisition_without_deleting(ui):
    app, db = ui
    save(db)
    client = app.server.test_client()
    queued = client.post('/api/storage/clear', json={'preview_token': 'unknown', 'confirmation': 'DELETE'})
    assert queued.status_code == 202
    command_id = queued.get_json()['command_id']
    db.process_commands()
    result = client.get('/api/commands/'+command_id).get_json()
    assert result['state'] == 'failed'
    with db._connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM readings').fetchone()[0] == 1
