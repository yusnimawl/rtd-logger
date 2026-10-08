"""LAN Dash interface. Importing this module never opens or imports sensor hardware."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import secrets

from .storage import Database
from .history import query_history, validate_range, _segmented
from .exports import export_csv
from .retention import storage_status, preview_delete
from .commands import CommandKind, CommandState
from .clock_sync import clock_is_synchronized
from .hardware_status import classify_rtd_input

CONFIGURED_CHANNELS = tuple(f"T{i:02d}" for i in range(1, 17))


def _capture_review(readings):
    """Format immutable capture values with age, window spread/drift, and faults."""
    result = {}
    for channel, item in readings.items():
        valid = [float(row["temperature_raw_c"]) for row in item.get("window", [])
                 if not row.get("fault") and row.get("temperature_raw_c") is not None]
        spread = max(valid) - min(valid) if valid else None
        drift = valid[-1] - valid[0] if len(valid) >= 2 else None
        result[channel] = {"original_c": item.get("original_c"), "timestamp_utc": item.get("timestamp_utc"),
                           "age_s": round(float(item.get("age_s", 0)), 2), "fault": item.get("fault") or "none",
                           "window_points": len(valid), "spread_c": spread, "drift_c": drift}
    return result


def _channel_metadata(channels, probes, modules, wirings):
    """Map per-channel form values to the immutable profile metadata shape."""
    values = {"probe_identity": probes, "module_configuration": modules, "wiring_configuration": wirings}
    result = {}
    for channel in channels:
        index = CONFIGURED_CHANNELS.index(channel) if channel in CONFIGURED_CHANNELS else None
        result[channel] = {"channel_identity": channel}
        for key, entries in values.items():
            entry = entries[index] if index is not None and index < len(entries) else None
            result[channel][key] = entry.strip() if isinstance(entry, str) and entry.strip() else "not recorded"
    return result


def _attach_reference(db, capture, reference_c, role, evidence=None):
    """Attach reference values to point IDs from a previously frozen capture."""
    if not capture or not capture.get("capture_id") or not capture.get("channels"):
        raise ValueError("mark a sample before entering the reference")
    if role not in ("fit", "validation"):
        raise ValueError("role must be fit or validation")
    points = {key: list(value) for key, value in (evidence or {}).items()}
    saved = []
    for channel in capture["channels"]:
        point_id = db.add_calibration_reference(capture["capture_id"], channel, reference_c, role=role)
        points.setdefault(role, []).append(point_id)
        saved.append(point_id)
    return points, saved


def _evidence_labels(evidence):
    return [(role, point_id) for role in ("fit", "validation") for point_id in (evidence or {}).get(role, [])]


def _profile_options(db):
    with db._connection() as conn:
        profiles = conn.execute("SELECT profile_id,created_utc FROM calibration_profiles ORDER BY created_utc DESC,profile_id").fetchall()
        return ([{"label": f"{r['profile_id']} · {r['created_utc']}", "value": r["profile_id"]} for r in profiles],
                [{"label": channel, "value": channel} for channel in CONFIGURED_CHANNELS])


def _available_channels(db):
    """Configured channel choices plus channel names already present in storage."""
    with db._connection() as conn:
        stored = {row[0] for row in conn.execute("SELECT DISTINCT channel FROM readings ORDER BY channel")}
    return [{"label": channel, "value": channel} for channel in sorted(set(CONFIGURED_CHANNELS) | stored)]


def _latest_readings(db):
    with db._connection() as conn:
        return [dict(row) for row in conn.execute("""SELECT r.channel,r.timestamp_utc,r.temperature_raw_c,
            r.temperature_corrected_c,r.resistance_ohm,r.fault,r.ic_status FROM readings r
            WHERE r.sample_id IN (
                SELECT (SELECT sample_id FROM readings last
                        WHERE last.channel=names.channel ORDER BY sample_id DESC LIMIT 1)
                FROM (SELECT DISTINCT channel FROM readings) names
            ) ORDER BY r.channel""")]


def _live_readings(db, start, end, channels=None, *, limit=12000):
    """Read a bounded recent window without historical aggregation or experiment joins.

    Fault rows remain gaps. The browser receives one trace per channel instead of
    one trace for every individual fault segment.
    """
    from .history import _stamp
    selection = tuple(channels or ())
    clause = " AND r.channel IN (" + ",".join("?" for _ in selection) + ")" if selection else ""
    with db._connection() as conn:
        rows = conn.execute(f"""SELECT r.timestamp_utc,r.channel,r.sample_id,
            r.temperature_raw_c,r.temperature_corrected_c,r.fault,c.boot_id
            FROM readings r JOIN sampling_cycles c USING(cycle_id)
            WHERE r.timestamp_utc >= ? AND r.timestamp_utc < ? {clause}
            ORDER BY r.timestamp_utc DESC,r.sample_id DESC LIMIT ?""",
            (_stamp(start), _stamp(end), *selection, limit + 1)).fetchall()
    capped = len(rows) > limit
    return list(_segmented(dict(row) for row in reversed(rows[:limit]))), capped


def _database_path(path=None):
    return path or os.environ.get("RTD_DATABASE", "/var/lib/rtd-logger/rtd_logger.sqlite3")


def _hardware_rows(readings, *, stale=False):
    """Return configured-channel rows, preserving unknown and stale explicitly."""
    latest = {row["channel"]: row for row in readings}
    rows = []
    for channel in CONFIGURED_CHANNELS:
        row = latest.get(channel, {"channel": channel, "ic_status": "UNKNOWN", "timestamp_utc": "—",
                                    "resistance_ohm": None, "fault": ""})
        row = dict(row)
        if stale:
            row["ic_status"] = "STALE · " + row["ic_status"]
        rows.append(row)
    return rows


def _origin_allowed(request):
    origin = request.headers.get("Origin")
    if not origin:
        return True
    from urllib.parse import urlsplit
    try:
        return urlsplit(origin).netloc.lower() == request.host.lower()
    except ValueError:
        return False


def create_app(database_path=None, *, simulated=False):
    """Create Dash lazily, failing with an actionable message when extras are absent."""
    try:
        from dash import Dash, dcc, html, Input, Output, State, ALL, no_update
        from flask import Response, jsonify, request, stream_with_context
        import plotly.graph_objects as go
        import plotly.io as pio
    except ImportError as exc:
        raise RuntimeError("Web interface requires Dash and Plotly; install project requirements first") from exc

    db_path = _database_path(database_path)
    db = Database(db_path)
    db.initialize()
    app = Dash(__name__, title="RTD Logger", suppress_callback_exceptions=True,
               assets_folder=os.path.join(os.path.dirname(__file__), "assets"),
               meta_tags=[{"name": "viewport", "content": "width=device-width, initial-scale=1"}])
    server = app.server
    app._rtd_simulated = bool(simulated)
    initial_profiles, initial_channels = _profile_options(db)
    initial_live_channels = _available_channels(db)
    initial_history_channels = _available_channels(db)
    app.layout = html.Div([
        html.Header([html.Div([html.P("TEMPERATURE MONITORING", className="eyebrow"), html.H1("RTD Logger")]),
                     html.P("16 channels · Continuous recording", className="header-note")]),
        dcc.Tabs(id="tabs", value="live", children=[
            dcc.Tab(label="Live", value="live"), dcc.Tab(label="History", value="history"),
            dcc.Tab(label="Calibration", value="calibration"), dcc.Tab(label="Storage", value="storage"),
            dcc.Tab(label="Hardware", value="hardware"),
            dcc.Tab(label="Guide", value="guide")], className="navigation",
                 parent_className="navigation-wrapper"),
        html.Main(id="page", tabIndex=-1), dcc.Interval(id="refresh", interval=1000, n_intervals=0),
        dcc.Store(id="selected-range"), dcc.Store(id="capture-data"), dcc.Store(id="cal-evidence", data={}),
        html.A("Skip to content", href="#page", className="skip-link"),
    ], className="app-shell")

    @server.get("/healthz")
    def healthz():
        health = db.health()
        clock_synchronized = clock_is_synchronized()
        storage_write_ok = health.error is None
        fresh = not health.stale
        return jsonify({"status": "ok" if storage_write_ok and fresh and clock_synchronized else "degraded",
                        "acquisition_fresh": fresh, "acquisition_stale": health.stale,
                        "storage_write_ok": storage_write_ok, "storage_write_failed": not storage_write_ok,
                        "clock_unverified": not clock_synchronized,
                        "heartbeat_utc": health.heartbeat_utc, "storage_error": health.error}), (200 if storage_write_ok and fresh and clock_synchronized else 503)

    @server.before_request
    def reject_cross_origin_posts():
        if request.method == "POST" and not _origin_allowed(request):
            return jsonify(error="Origin does not match Host"), 403

    @server.get("/WIRING.md")
    def wiring_guide():
        from flask import send_from_directory
        return send_from_directory(os.path.dirname(os.path.dirname(__file__)), "WIRING.md")

    @server.post("/api/commands")
    def submit_command():
        if not _origin_allowed(request):
            return jsonify(error="Origin does not match Host"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) - {"kind", "payload", "command_id"}:
            return jsonify(error="Expected kind, payload, and optional command_id"), 400
        kind, payload = data.get("kind"), data.get("payload", {})
        try:
            normalized = CommandKind(kind).value
            command_id = data.get("command_id") or secrets.token_urlsafe(18)
            if normalized != CommandKind.CLEAR_LOGS.value:
                queued_id = db.enqueue_command(normalized, payload, command_id)
            else:
                raise ValueError("unsupported browser command")
        except (TypeError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(command_id=queued_id, state="pending"), 202

    @server.get("/api/commands/<command_id>")
    def command_status(command_id):
        command = db.get_command(command_id)
        if command is None:
            return jsonify(error="unknown command"), 404
        return jsonify(command_id=command.command_id, state=command.state.value,
                       result=command.result, error=command.error)

    @server.post("/api/storage/preview")
    def clear_preview():
        if not _origin_allowed(request):
            return jsonify(error="Origin does not match Host"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) - {"cutoff_utc"}:
            return jsonify(error="Expected optional cutoff_utc"), 400
        try:
            preview = preview_delete(db, data.get("cutoff_utc"))
        except (TypeError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(preview)

    @server.post("/api/storage/clear")
    def clear_history():
        if not _origin_allowed(request):
            return jsonify(error="Origin does not match Host"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) != {"preview_token", "confirmation"}:
            return jsonify(error="Expected preview_token and confirmation"), 400
        try:
            cid = secrets.token_urlsafe(18)
            db.enqueue_command(CommandKind.CLEAR_LOGS, data, cid)
        except (TypeError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(command_id=cid, state="pending"), 202

    @server.get("/api/history.csv")
    def history_csv():
        args = request.args
        start, end = args.get("start"), args.get("end")
        channels = args.getlist("channel") or None
        try:
            validate_range(start, end)
            content = export_csv(db, start, end, channels)
        except (TypeError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        return Response(stream_with_context(content), mimetype="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="rtd-history.csv"'})

    def field(label, control, hint=None):
        control_id = getattr(control, "id", None)
        # Pattern-matching IDs serialize to JSON; a wrapping label avoids brittle for values.
        label_node = html.Label([html.Span(label), control]) if isinstance(control_id, dict) else html.Div([
            html.Label(label, htmlFor=control_id), control])
        return html.Div([label_node, html.P(hint, className="hint") if hint else None], className="field")

    def status(component_id):
        return html.Div(id=component_id, role="status", **{"aria-live": "polite"}, className="feedback")

    def modes(component_id):
        return html.Fieldset([html.Legend("Temperature display"), dcc.RadioItems(id=component_id,
            options=[{"label": "Original", "value": "original"}, {"label": "Calibrated", "value": "corrected"},
                     {"label": "Both", "value": "both"}], value="both", className="radio-group")], className="mode-field")

    def card(title, children, class_name=""):
        return html.Section([html.H3(title), *children], className="card " + class_name)

    def graph(component_id):
        plot = dcc.Graph(id=component_id, figure=finish_figure(go.Figure(), live=component_id == "live-graph"),
                         config={"displaylogo": False, "responsive": True})
        # Continuous refresh must not hide the previous plot behind a loading overlay.
        return plot if component_id == "live-graph" else dcc.Loading(plot, type="circle")

    @app.callback(Output("page", "children"), Input("tabs", "value"))
    def render_page(tab):
        if tab == "live":
            return html.Div([html.H2("Live readings"), html.P("Latest saved temperatures and the last 10 minutes of readings.", className="intro"),
                dcc.Interval(id="live-refresh", interval=1000, n_intervals=0),
                html.Div(id="live-health", className="health-summary"),
                card("Experiment markers", [html.P("Recording continues automatically. Use markers to label an experiment for later analysis."),
                    field("Experiment name", dcc.Input(id="experiment-name", placeholder="e.g. Water bath test", debounce=True)),
                    html.Div([html.Button("Start experiment", id="start-experiment", className="primary"),
                              html.Button("End experiment", id="stop-experiment")], className="actions"),
                    html.Div(id="active-experiment", className="feedback"), status("experiment-command-state")]),
                card("Temperature trend", [html.Div([
                    field("Channels", dcc.Dropdown(id="live-channels", options=initial_live_channels, value=[], multi=True,
                        placeholder="All channels"), "Leave empty to show all channels."), modes("live-mode")], className="form-grid"),
                    graph("live-graph")]),
                card("Latest saved values", [html.Div(id="live-table", className="table-scroll", tabIndex=0,
                    role="region", **{"aria-label": "Latest saved channel readings"})])])
        if tab == "history":
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("Asia/Jakarta"))
            return html.Div([html.H2("History"), html.P("Choose a time range, review the graph, then download the saved readings. Times use Asia/Jakarta (UTC+7).", className="intro"),
                card("Select readings", [html.Div([
                    field("From (Asia/Jakarta)", dcc.Input(id="history-start", type="datetime-local", value=(now-timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"))),
                    field("Until (Asia/Jakarta)", dcc.Input(id="history-end", type="datetime-local", value=now.strftime("%Y-%m-%dT%H:%M")))], className="form-grid"),
                    html.Div([html.Button("Today", id="range-today"), html.Button("Last hour", id="range-hour"),
                              html.Button("Last 24 hours", id="range-day")], className="actions"),
                    html.Div([field("Channels", dcc.Dropdown(id="history-channels", options=initial_history_channels, value=[], multi=True,
                        placeholder="All channels"), "Leave empty to include every channel."), modes("history-mode")], className="form-grid"),
                    html.Button("Show readings", id="history-plot", className="primary"), status("history-message")]),
                card("Saved temperature trend", [graph("history-graph"), html.A("Download CSV", id="csv-link", href="#", className="download-link", **{"aria-disabled": "true"}),
                    html.P("CSV contains all saved rows in the plotted range, including faults. Change a filter? Select Show readings to update the download.", className="hint")])])
        if tab == "calibration":
            identity_fields = [html.Fieldset([html.Legend(channel),
                field("Probe identity", dcc.Input(id={"type": "probe-id", "channel": channel}, placeholder="Probe label or serial")),
                field("Module configuration", dcc.Input(id={"type": "module-id", "channel": channel}, placeholder="Board / reference resistor")),
                field("Wiring configuration", dcc.Input(id={"type": "wiring-id", "channel": channel}, placeholder="e.g. 3-wire"))], className="identity-card") for channel in CONFIGURED_CHANNELS]
            return html.Div([html.H2("Calibration"), html.P("Capture stable readings, enter your reference, then review a calibration profile before activation.", className="intro"),
                card("Prepare the bath", [html.P("Stir a well mixed bath from room temperature through 50 °C maximum. Keep probes immersed without touching the vessel; keep electronics dry. Wait for stable readings."),
                    html.P("Fit at least three distinct temperature levels, preferably four. Independently validate around 35 °C. The initial acceptance threshold is 0.5 °C; it does not promise probe accuracy. Settling advice does not prove reference stability.")]),
                card("1. Capture and enter a reference", [
                    field("Channels to calibrate", dcc.Dropdown(id="cal-channels", options=[{"label": c, "value": c} for c in CONFIGURED_CHANNELS], value=[], multi=True, placeholder="Select channels")),
                    html.Button("Mark sample", id="mark-capture", className="primary"), status("capture-result"),
                    field("Reference temperature (°C)", dcc.Input(id="reference-c", type="number", min=0, max=50, step="any"), "Enter the reference thermometer reading for the frozen sample."),
                    html.Fieldset([html.Legend("Use this reference for"), dcc.RadioItems(id="cal-role", options=[{"label":"Fit","value":"fit"},{"label":"Independent validation","value":"validation"}], value="fit", className="radio-group")]),
                    html.Button("Save reference", id="save-reference"), status("cal-status"), html.Div(id="evidence-list")]),
                card("2. Identify and review", [html.Details([html.Summary("Channel and hardware identity"), html.Div(identity_fields, className="identity-grid")]),
                    html.Div([field("Reference model", dcc.Input(id="external-model", placeholder="Not recorded")),
                        field("Reference certificate", dcc.Input(id="external-certificate", placeholder="Not recorded")),
                        field("Reference uncertainty (°C)", dcc.Input(id="reference-uncertainty", placeholder="Not recorded"))], className="form-grid"),
                    html.Button("Review / create profile", id="create-profile", className="primary"), status("profile-review")]),
                card("3. Apply a reviewed profile", [field("Reviewed profile", dcc.Dropdown(id="profile-id", options=initial_profiles, placeholder="Select a profile")),
                    field("Channel", dcc.Dropdown(id="profile-channel", options=initial_channels, placeholder="All profile channels"), "Activation applies to all profile channels if empty. Reverting requires a channel."),
                    field("Confirm change", dcc.Input(id="cal-confirm", placeholder="ACTIVATE or REVERT"), "Type ACTIVATE to apply, or REVERT to restore the original conversion."),
                    html.Div([html.Button("Activate", id="activate-profile", className="primary"), html.Button("Revert", id="revert-profile")], className="actions"), status("profile-status")])])
        if tab == "storage":
            return html.Div([html.H2("Storage"), html.P("Check available space and review a cleanup before removing saved measurements.", className="intro"),
                card("Storage health", [html.Div(id="storage-state", className="health-summary")]),
                card("Clear measurement history", [html.P("Download records from History before cleanup. Calibration evidence is retained. Measurement history is never removed automatically."),
                    field("Delete readings before (UTC)", dcc.Input(id="delete-cutoff", type="text", placeholder="e.g. 2026-10-01T00:00:00Z"), "Use an explicit UTC timestamp ending in Z. Leave blank to clear all measurement history."),
                    html.Button("Preview cleanup", id="preview-clear"), html.Pre(id="delete-preview"),
                    field("Confirm deletion", dcc.Input(id="delete-confirm", placeholder="DELETE"), "Review the preview above, then type DELETE. This removes the previewed measurement records."),
                    html.Button("Delete previewed readings", id="confirm-clear", className="danger"), status("delete-state")], "danger-zone")])
        if tab == "hardware":
            return html.Div([html.H2("Hardware status"), html.P("Review communication and RTD input checks for each configured channel.", className="intro"),
                html.Div(id="hardware-health", className="health-summary"),
                card("Channel checks", [html.Div(id="hardware-table", className="table-scroll", tabIndex=0, role="region", **{"aria-label": "Hardware checks by channel"})]),
                html.Details([html.Summary("How to interpret these checks"), html.P("IC OK means the MAX31865 configuration register responds as configured over SPI. It does not prove cable continuity, correct terminal wiring, a connected RTD, or temperature accuracy. RTD input labels are advisory only; the 90–130 Ω band is a broad PT100 check.")])])
        return html.Div([html.H2("Guide"), html.P("Logging runs continuously from boot. Start and stop controls mark experiment boundaries; they do not stop acquisition. A fresh heartbeat means acquisition is running. The live page warns while operating-system time synchronization is unverified; timestamps may be inaccurate until the Pi clock synchronizes. A storage write failure means the displayed latest values may not have been saved; use the separate save-status indicator."),
            html.H3("Faults and troubleshooting"), html.P("NOT FOUND: check module power, SPI wiring, and chip-select assignment. NO DATA: check probe wiring and RTD connection. RTD high/low threshold: inspect probe resistance and configured limits. REFIN / FORCE open: check the matching RTD lead and connector. Over/under voltage: check supply and wiring. READ ERROR or storage failure: inspect the service log and storage page; saved rows remain distinguishable from live readings."),
            html.P("History ranges use Asia/Jakarta time; CSV includes every saved row in the selected range. In Colab, upload the CSV, parse timestamp_utc as UTC, convert timestamp_local with its timezone offset, filter experiment_id, inspect fault and timestamp gaps, pivot by channel, and plot temp_raw_c against temp_corrected_c."),
            html.P("For power loss, SQLite WAL/FULL protects committed transactions, but an in-flight cycle can be lost and software cannot prevent SD-card damage. After restart, an open experiment is marked interrupted at its last saved sample; download records and maintain a consistent SQLite backup."),
            html.A("Wiring reference", href="/WIRING.md")])

    def finish_figure(fig, *, live=False):
        fig.update_layout(template="plotly_white", height=400, margin=dict(l=48, r=16, t=24, b=48),
            font=dict(family="system-ui, sans-serif", size=14, color="#172b45"),
            xaxis_title="Time (UTC)", yaxis_title="Temperature (°C)",
            legend=dict(orientation="h", y=-0.25), uirevision="live" if live else None)
        if not fig.data:
            fig.add_annotation(text="No valid temperatures to plot.<br>Check channel faults and acquisition status." if live else "No saved readings in this range.<br>Choose another range or check acquisition status.",
                x=.5, y=.5, xref="paper", yref="paper", showarrow=False, font=dict(size=14))
        return fig

    @app.callback(Output("live-health", "children"), Output("live-graph", "figure"), Output("live-table", "children"), Output("active-experiment", "children"),
                  Input("live-refresh", "n_intervals"), Input("live-channels", "value"), Input("live-mode", "value"),
                  running=[(Output("live-refresh", "disabled"), True, False)])
    def live_update(_ticks, channels, mode):
        health = db.health()
        clock_synchronized = clock_is_synchronized()
        status = f"Acquisition {'stale' if health.stale else 'fresh'}; database writes {'failed' if health.error else 'healthy'}; clock {'verified' if clock_synchronized else 'UNVERIFIED — timestamps may be inaccurate'}" + (f": {health.error}" if health.error else "")
        with db._connection() as conn:
            active = conn.execute("SELECT name FROM experiments WHERE status='active'").fetchone()
        experiment_summary = f"Active experiment: {active['name']}" if active else "No active experiment. Readings are saved as background logging."
        end = datetime.now(timezone.utc); start = end - timedelta(minutes=10)
        try:
            rows, capped = _live_readings(db, start, end, channels)
            fig = go.Figure()
            fields = ("temperature_raw_c",) if mode == "original" else ("temperature_corrected_c",) if mode == "corrected" else ("temperature_raw_c", "temperature_corrected_c")
            channel_names = sorted({row["channel"] for row in rows})
            palette = pio.templates["plotly_white"].layout.colorway
            for channel in channel_names:
                points = [row for row in rows if row["channel"] == channel]
                color_index = CONFIGURED_CHANNELS.index(channel) if channel in CONFIGURED_CHANNELS else channel_names.index(channel)
                for field in fields:
                    x, y = [], []
                    for row in points:
                        if row["gap_before"] or row["boot_change"]:
                            x.append(row["timestamp_utc"]); y.append(None)
                        x.append(row["timestamp_utc"]); y.append(row.get(field))
                    if any(value is not None for value in y):
                        fig.add_scatter(x=x, y=y, mode="lines+markers", marker=dict(size=3),
                            connectgaps=False, name=f"{channel} {'original' if field == 'temperature_raw_c' else 'calibrated'}",
                            legendgroup=channel, line=dict(color=palette[color_index % len(palette)],
                                dash="solid" if field == "temperature_raw_c" else "dot"))
            latest = _latest_readings(db)
            if channels:
                latest = [row for row in latest if row["channel"] in channels]
            table = html.Table([html.Thead(html.Tr([html.Th(label) for label in ("Channel", "UTC", "Original °C", "Corrected °C", "Resistance Ω", "Fault")])),
                html.Tbody([html.Tr([html.Td(f"{row[key]:.2f}" if isinstance(row[key], float) else (row[key] or ("OK" if key == "fault" else "—"))) for key in
                    ("channel", "timestamp_utc", "temperature_raw_c", "temperature_corrected_c", "resistance_ohm", "fault")]) for row in latest])])
            health_items = html.Div([
                html.Div([html.Strong("Acquisition"), "Not updating — check the acquisition service" if health.stale else "Receiving readings"], className="health-item warning" if health.stale else "health-item"),
                html.Div([html.Strong("Saving"), f"Write failed: {health.error}" if health.error else "Database writes healthy"], className="health-item warning" if health.error else "health-item"),
                html.Div([html.Strong("Clock"), "Time verified" if clock_synchronized else "Unverified — timestamps may be inaccurate"], className="health-item" if clock_synchronized else "health-item warning")
            ], className="health-items")
            if capped:
                health_items.children.append(html.Div("Showing the newest 12,000 readings. Use History for the complete range.", className="health-item"))
            return health_items, finish_figure(fig, live=True), (table if latest else html.P("No saved readings yet. Check that the acquisition service is running.")), experiment_summary
        except Exception as exc:
            return f"{status}; history unavailable: {exc}", finish_figure(go.Figure(), live=True), html.Div("Latest saved values unavailable"), experiment_summary

    @app.callback(Output("live-channels", "options"), Input("refresh", "n_intervals"))
    def refresh_live_channels(_ticks):
        return _available_channels(db)

    @app.callback(Output("hardware-health", "children"), Output("hardware-table", "children"),
                  Input("tabs", "value"), Input("refresh", "n_intervals"))
    def refresh_hardware(tab, _ticks):
        if tab != "hardware":
            return no_update, no_update
        health = db.health()
        stale = health.stale or not health.healthy
        rows = _hardware_rows(_latest_readings(db), stale=stale)
        if health.stale:
            state = "STALE — acquisition is not updating; showing last saved checks"
        elif health.error:
            state = f"STALE — latest database write failed; showing last saved checks ({health.error})"
        else:
            state = "Live saved status · refreshes every second"
        headers = ("Channel", "IC status", "Check time (UTC)", "RTD input (advisory)", "Resistance Ω", "Driver fault")
        table_rows = []
        for row in rows:
            table_rows.append(html.Tr([html.Td(row["channel"]), html.Td(row["ic_status"]),
                html.Td(row["timestamp_utc"]), html.Td(classify_rtd_input(row)),
                html.Td(row["resistance_ohm"] if row["resistance_ohm"] is not None else "—"),
                html.Td(row["fault"] or "—")]))
        table = html.Table([html.Thead(html.Tr([html.Th(value) for value in headers])), html.Tbody(table_rows)])
        return state, table

    @app.callback(Output("experiment-command-state", "children"), Input("start-experiment", "n_clicks"),
                  Input("stop-experiment", "n_clicks"), Input("refresh", "n_intervals"),
                  State("experiment-name", "value"), State("experiment-command-state", "children"), prevent_initial_call=True)
    def experiment_control(start_clicks, stop_clicks, _ticks, name, current):
        from dash import ctx
        if ctx.triggered_id == "refresh":
            if not current or "Pending" not in current or "(" not in current:
                return no_update
            command = db.get_command(current.rsplit("(", 1)[-1].rstrip(")"))
            if command is None or command.state is CommandState.PENDING:
                if command and command.payload.get("preview_token"):
                    progress = command.result or {}
                    return f"Pending deletion: {progress.get('deleted_rows', 0)} / {progress.get('total_rows', '?')} rows"
                return current
            if command.state is CommandState.SUCCEEDED:
                return "Experiment started. Recording continues." if command.kind is CommandKind.START_EXPERIMENT else "Experiment ended. Background recording continues."
            return f"{command.state.value.title()}: {command.error or 'Please try again.'}"
        kind = "start_experiment" if ctx.triggered_id == "start-experiment" else "stop_experiment"
        payload = {"name": name or ""} if kind == "start_experiment" else {}
        try:
            cid = db.enqueue_command(kind, payload, secrets.token_urlsafe(18))
            return f"Pending acquisition acknowledgement ({cid})"
        except (TypeError, ValueError) as exc:
            return f"Failed: {exc}"

    @app.callback(Output("storage-state", "children"), Output("storage-state", "title"), Input("refresh", "n_intervals"))
    def refresh_storage(_ticks):
        try:
            state = storage_status(db)
            summary = f"Free {state['free_percent']:.1f}% · database {state['database_bytes']} B · WAL {state['wal_bytes']} B · oldest {state['oldest_row_utc'] or 'none'} · alert {state['alert'] or 'none'}"
            if not state["logging_healthy"]: summary += f" · SAVE FAILURE: {state['logging_error']}"
            if state["remaining_days_estimate"] is not None: summary += f" · estimated {state['remaining_days_estimate']:.1f} days remaining (uncertain)"
            return summary, summary
        except Exception as exc:
            return f"Storage status failed: {exc}", "critical"

    @app.callback(Output("history-message", "children"), Output("history-graph", "figure"),
                  Output("csv-link", "href"), Output("csv-link", "aria-disabled"),
                  Output("history-start", "value"), Output("history-end", "value"),
                  Input("history-plot", "n_clicks"), Input("range-today", "n_clicks"),
                  Input("range-hour", "n_clicks"), Input("range-day", "n_clicks"),
                  State("history-start", "value"), State("history-end", "value"),
                  State("history-channels", "value"), State("history-mode", "value"), prevent_initial_call=True)
    def plot_history(_plot, _today, _hour, _day, start_value, end_value, channels, mode):
        from dash import ctx
        from zoneinfo import ZoneInfo
        local_zone = ZoneInfo("Asia/Jakarta")
        now = datetime.now(timezone.utc)
        if ctx.triggered_id == "range-hour":
            start_value, end_value = (now-timedelta(hours=1)).astimezone(local_zone).isoformat(timespec="minutes"), now.astimezone(local_zone).isoformat(timespec="minutes")
        elif ctx.triggered_id == "range-day":
            start_value, end_value = (now-timedelta(hours=24)).astimezone(local_zone).isoformat(timespec="minutes"), now.astimezone(local_zone).isoformat(timespec="minutes")
        elif ctx.triggered_id == "range-today":
            local_now = now.astimezone(local_zone)
            start_value = local_now.replace(hour=0,minute=0,second=0,microsecond=0).isoformat(timespec="minutes")
            end_value = local_now.isoformat(timespec="minutes")
        try:
            if not start_value or not end_value:
                raise ValueError("enter both From and Until")
            result = query_history(db, start_value, end_value, channels or None, mode or "both", limit=10000)
            rows = result["rows"]
            fig = go.Figure()
            fields = ("temperature_raw_c",) if mode == "original" else ("temperature_corrected_c",) if mode == "corrected" else ("temperature_raw_c", "temperature_corrected_c")
            for channel in sorted({r["channel"] for r in rows}):
                for field in fields:
                    selected = [r for r in rows if r["channel"] == channel]
                    groups = {}
                    for row in selected: groups.setdefault(row["segment_id"], []).append(row)
                    for segment, points in groups.items():
                        fig.add_scatter(x=[p["timestamp_utc"] for p in points], y=[p.get(field) for p in points], mode="lines", name=f"{channel} {'original' if field == 'temperature_raw_c' else 'calibrated'}",
                            legendgroup=f"{channel}-{field}", showlegend=segment == min(groups),
                            line=dict(color=pio.templates["plotly_white"].layout.colorway[sorted({r["channel"] for r in rows}).index(channel) % 10],
                                      dash="solid" if field == "temperature_raw_c" else "dot"))
            from urllib.parse import urlencode
            href_query = urlencode([("start", start_value), ("end", end_value), *[("channel", c) for c in (channels or [])]])
            notice = f"{len(rows)} of {result['sample_count']} graph points" + ("; downsampled to preserve extrema and gaps" if result["downsampled"] else "")
            visible_start = datetime.fromisoformat(start_value).astimezone(local_zone).strftime("%Y-%m-%dT%H:%M") if datetime.fromisoformat(start_value).tzinfo else start_value
            visible_end = datetime.fromisoformat(end_value).astimezone(local_zone).strftime("%Y-%m-%dT%H:%M") if datetime.fromisoformat(end_value).tzinfo else end_value
            return notice, finish_figure(fig), "/api/history.csv?" + href_query, "false", visible_start, visible_end
        except Exception as exc:
            return f"History error: {exc}", finish_figure(go.Figure()), "#", "true", no_update, no_update

    @app.callback(Output("history-channels", "options"), Input("refresh", "n_intervals"))
    def refresh_history_channels(_ticks):
        return _available_channels(db)

    @app.callback(Output("capture-result", "children"), Output("capture-data", "data"),
                  Input("mark-capture", "n_clicks"),
                  State("cal-channels", "value"), prevent_initial_call=True)
    def mark_capture(_click, channels):
        try:
            capture = db.capture_latest(channels or [])
            summary = _capture_review(capture.readings)
            return f"Frozen capture {capture.capture_id}; maximum capture age {capture.age_s:.2f}s. Per-channel age, window spread/drift, and fault review: {summary}", {
                "capture_id": capture.capture_id, "channels": list(capture.readings)}
        except Exception as exc:
            return f"Capture rejected: {exc}", no_update

    @app.callback(Output("cal-status", "children"), Output("cal-evidence", "data"), Output("evidence-list", "children"),
                  Input("save-reference", "n_clicks"), State("capture-data", "data"),
                  State("reference-c", "value"), State("cal-role", "value"), State("cal-evidence", "data"), prevent_initial_call=True)
    def save_reference(_click, capture, reference, role, evidence):
        try:
            points, saved = _attach_reference(db, capture, reference, role, evidence)
            rows = [html.Li(f"{label}: {point_id}") for label, point_id in _evidence_labels(points)]
            return f"Reference attached to frozen capture {capture['capture_id']}: {', '.join(saved)}", points, html.Ul(rows)
        except Exception as exc:
            return f"Reference not saved: {exc}", evidence or {}, no_update

    @app.callback(Output("profile-review", "children"), Output("profile-id", "value"),
                  Input("create-profile", "n_clicks"), State("cal-evidence", "data"), State("cal-channels", "value"),
                  State({"type": "probe-id", "channel": ALL}, "value"), State({"type": "module-id", "channel": ALL}, "value"), State({"type": "wiring-id", "channel": ALL}, "value"),
                  State("external-model", "value"), State("external-certificate", "value"), State("reference-uncertainty", "value"), prevent_initial_call=True)
    def create_profile(_click, evidence, channels, probe, module, wiring, model, certificate, uncertainty):
        try:
            evidence = evidence or {}
            ids_fit, ids_val = evidence.get("fit", []), evidence.get("validation", [])
            channel_meta = _channel_metadata(channels or [], probe or [], module or [], wiring or [])
            ref_meta = {"model": model or "not recorded", "certificate": certificate or "not recorded", "uncertainty": str(uncertainty) if uncertainty is not None else "not recorded"}
            pid = db.create_calibration_profile(ids_fit, ids_val, reference_metadata=ref_meta, channel_metadata=channel_meta)
            profile = db.get_calibration_profile(pid)
            details = {"channel_fits": profile["channels"], "fit_residuals": profile["fit_points"], "validation_errors": profile["validation_results"]}
            return f"Profile {pid}: {details}. Review residuals, independent validation errors, pass status, and ranges before activation.", pid
        except Exception as exc:
            return f"Profile rejected: {exc}", no_update

    @app.callback(Output("profile-status", "children"), Input("activate-profile", "n_clicks"),
                  Input("revert-profile", "n_clicks"), Input("refresh", "n_intervals"),
                  State("profile-id", "value"), State("profile-channel", "value"),
                  State("cal-confirm", "value"), State("profile-status", "children"), prevent_initial_call=True)
    def profile_control(_activate, _revert, _ticks, profile_id, channel, confirmation, current):
        from dash import ctx
        if ctx.triggered_id == "refresh":
            if not current or "pending" not in current.lower() or "(" not in current:
                return no_update
            command = db.get_command(current.rsplit("(", 1)[-1].rstrip(")"))
            if command is None or command.state is CommandState.PENDING:
                return current
            return f"Calibration command {command.state.value}: {command.error or command.result}"
        try:
            if ctx.triggered_id == "activate-profile":
                if confirmation != "ACTIVATE": raise ValueError("type ACTIVATE to confirm profile activation")
                if not profile_id: raise ValueError("select a reviewed profile")
                cid = db.enqueue_command(CommandKind.ACTIVATE_CALIBRATION, {"profile_id": profile_id, "channels": [channel] if channel else None}, secrets.token_urlsafe(18))
                return f"Calibration activation pending acquisition acknowledgement ({cid})"
            if confirmation != "REVERT": raise ValueError("type REVERT to confirm profile reversion")
            if not channel: raise ValueError("select a channel")
            cid = db.enqueue_command(CommandKind.REVERT_CALIBRATION, {"channel": channel}, secrets.token_urlsafe(18))
            return f"Calibration reversion pending acquisition acknowledgement ({cid})"
        except Exception as exc:
            return f"Calibration change failed: {exc}"

    @app.callback(Output("profile-id", "options"), Output("profile-channel", "options"), Input("refresh", "n_intervals"))
    def refresh_profile_choices(_ticks):
        return _profile_options(db)

    # Storage preview is intentionally a browser-visible, short-lived review token.
    @app.callback(Output("delete-preview", "children"), Input("preview-clear", "n_clicks"), State("delete-cutoff", "value"), prevent_initial_call=True)
    def show_delete_preview(_click, cutoff):
        try:
            value = preview_delete(db, cutoff.strip() if cutoff and cutoff.strip() else None)
            return str(value)
        except Exception as exc:
            return f"Preview failed: {exc}"

    @app.callback(Output("delete-state", "children"), Input("confirm-clear", "n_clicks"), Input("refresh", "n_intervals"),
                  State("delete-preview", "children"), State("delete-confirm", "value"), State("delete-state", "children"), prevent_initial_call=True)
    def submit_clear(_click, _ticks, raw_preview, confirmation, current):
        from dash import ctx
        if ctx.triggered_id == "refresh":
            if not current or "queued" not in current.lower() or "(" not in current:
                return no_update
            cid = current.rsplit("(", 1)[-1].rstrip(")")
            command = db.get_command(cid)
            if command is None or command.state is CommandState.PENDING:
                progress = command.result or {} if command else {}
                return f"Deletion queued: {progress.get('deleted_rows', 0)} / {progress.get('total_rows', '?')} rows ({cid})"
            return f"Deletion {command.state.value}: {command.error or command.result}"
        import ast
        try:
            preview = ast.literal_eval(raw_preview)
            if confirmation != "DELETE": raise ValueError("type DELETE to confirm")
            cid = secrets.token_urlsafe(18)
            db.enqueue_command(CommandKind.CLEAR_LOGS, {"preview_token": preview["preview_token"], "confirmation": confirmation}, cid)
            return f"Deletion queued; waiting for acquisition acknowledgement ({cid})"
        except Exception as exc:
            return f"Clear not queued: {exc}"

    return app


def main():
    app = create_app()
    host = os.environ.get("RTD_HOST", "0.0.0.0")
    try:
        port = int(os.environ.get("RTD_PORT", "8050"))
    except ValueError as exc:
        raise SystemExit("RTD_PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SystemExit("RTD_PORT must be between 1 and 65535")
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
