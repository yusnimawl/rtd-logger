# RTD logger server design

This design extends the existing Raspberry Pi 3 MAX31865 logger into a local network Dash application. It continuously saves all 16 channels from boot, marks experiments through the browser, calibrates individual channels against manually entered reference readings, and exports data for Google Colab. This document is for review before implementation.

## Hardware and measurement scope

Retain the SPI and chip-select mapping in `max31865_logger.py` and `WIRING.md`. Probes are Class A, 3-wire PT100. The current 430 ohm reference-resistor default must be checked against each actual module. Calibration covers room temperature through 50 degrees Celsius, with the actual accepted calibration endpoints determining the valid range.

Use a stirred, heated water bath and an external reference thermometer read manually. Its model, certificate, and uncertainty are presently unknown. Allow those details to be entered later; until then display them as not recorded. Report agreement with the reference, not certified absolute accuracy. Software does not control the heater.

## Services and data ownership

Run an acquisition service separately from the Dash web service. Install service definitions for automatic boot startup. Only acquisition owns SPI and GPIO; disable duplicate acquisition through process locking. The web service restarting or a browser closing must not interrupt collection.

Proposed implementation: acquisition owns measurement and state writes to SQLite. Dash reads through short-lived connections and submits commands through a durable command table. Commands have unique IDs, pending/succeeded/failed states, timestamps, and results. Process commands transactionally and idempotently. Expire unprocessed commands after a service restart instead of unexpectedly starting an old experiment or clearing data. Web controls confirm completion only after acknowledgement.

Initially sample about once per second and refresh the live display once per second. Read channels sequentially, with individual reading timestamps and a shared sampling-cycle ID; do not imply simultaneous acquisition. Use monotonic scheduling and UTC wall-clock timestamps. Display timezone is Asia/Jakarta. Record boot identifiers and clock discontinuities. On a Pi without a reliable clock, visibly flag unverified wall-clock time until system synchronization is confirmed.

Serve on the local network; internet exposure is outside scope. Treat devices on that network as trusted operators for this initial version. Validate server-side inputs and protect destructive/control requests against cross-site submission.

## Continuous storage and experiments

Save every cycle from boot, including when no experiment is active. Stop experiment only closes a marker; it never stops measurement storage. Allow one active experiment at a time, with a name, ID, start, end, status, and calibration profile association.

Commit each sampling cycle using SQLite WAL mode and synchronous FULL. Preserve the uncorrected converted temperature, resistance, corrected temperature, fault, calibration profile ID, channel, timestamp, boot ID, and sample ID. Faulty readings have null measurement values where unavailable; do not substitute zero. Store uncalibrated readings with corrected temperature null and show their original value with an uncalibrated label.

On boot, close an open experiment as interrupted at its last saved sample, explicitly labelled last known sample rather than exact outage time. Resume background logging with a new boot ID. Do not restart that experiment. Distinguish a restarted acquisition process from a new OS boot in service-run metadata. All committed data remains available, subject to storage hardware reliability; a power cut can lose an in-flight transaction and software cannot guarantee against SD-card damage.

Use one database without daily rollover. Proposed schema separates sampling cycles, channel readings, experiments, service runs, calibration profiles and coefficients, calibration/validation captures, commands, and events. Index timestamp queries and sample/channel relationships. Keep capture evidence independent of disposable measurement history so deleting logs does not invalidate a saved profile.

## Web pages

- Live: temperatures, faults, acquisition heartbeat, saving status, selectable traces, original/corrected toggle, experiment name and Start/Stop controls.
- Calibration: guided capture, reference entry, point review, fit review, validation, activation and reverting.
- History: From and Until date/time inputs, channel selection, original/corrected/both, Plotly graph, and CSV export. Include Today, Last hour, Last 24 hours, and experiment selection.
- Storage: disk usage, database usage, retention estimate, alerts, and guarded deletion.
- Guide: operation, wiring links, calibration procedure, recovery, downloads, storage, and troubleshooting.

Historical selection uses an inclusive start and exclusive end. Interpret date inputs in Asia/Jakarta and convert to UTC. Reject empty or reversed ranges. Use bounded graph queries and downsampling that preserves extrema and explicit gaps. Display a downsampling notice. Never join lines across faults, boot interruptions, or significant acquisition gaps. CSV exports are not downsampled.

## CSV and Colab

Generate downloads on request for an experiment, local calendar day, or selected time range. Use one row per channel per sample. Include `timestamp_utc`, `timestamp_local`, `boot_id`, `sample_id`, `experiment_id`, `channel`, `temp_raw_c`, `temp_corrected_c`, `resistance_ohm`, `fault`, and `calibration_id`. Here raw temperature means the original RTD conversion before user calibration, not raw ADC counts. Empty experiment ID means background logging.

Export every saved sample matching the selected channels and interval, in deterministic timestamp/sample/channel order. Use a fixed export cutoff and bounded chunks or a temporary export artifact so a large download does not consume unbounded RAM or hold a long database transaction that blocks maintenance. An original/calibrated graph toggle does not remove the original measurement columns from CSV. Neutralize spreadsheet formula prefixes in any user-entered text included in exports.

Provide a runnable Colab example to load CSV, parse timezone-aware timestamps, filter experiments, inspect faults and gaps, pivot channels, and plot original versus corrected readings.

## Calibration workflow

Keep stirring while heating and settling. Suggested points are room temperature, approximately 30, 40, and 50 degrees Celsius, provided they are distinct. Enter actual reference readings, not heater setpoints. Validate separately around 35 degrees Celsius. Guidance explains immersion, avoiding vessel contact, keeping electronics dry, and different probe response times.

Mark sample freezes the latest completed original measurements and their timestamps for selected channels. Return those timestamps and sample age immediately; reject marking if acquisition is stale. Reference entry happens afterward and attaches to that frozen capture. Do not associate the entered reference with the later submission time. Preserve a nearby original-reading window for spread/drift inspection, but do not average a long changing-temperature window against a single reference observation.

Show drift, spread, faults, and capture age. Settling thresholds are configurable advisory settings, not proof of bath uniformity or reference stability. Reject nonfinite reference values, faulted channel captures, repeated identical fit inputs, and ill-conditioned fits. Allow individual point exclusion with a recorded reason.

Fit `corrected = a * original + b` separately for each channel using at least three distinct accepted temperature levels; recommend four. Fit original readings only, never previously corrected values. Show coefficients, point residuals, RMSE, maximum absolute fit residual, number of points, and covered range. Do not automatically increase polynomial degree.

Separate validation points from fitting. Show their signed and absolute errors with a configurable acceptance threshold initially 0.5 degrees Celsius against the reference. This threshold is an operator criterion, not a promised accuracy. Require at least one independent passing validation point per channel before normal activation; channels that fail remain on their previous profile or uncalibrated. Clearly distinguish training residuals from validation errors.

Profiles are immutable versions containing coefficients, evidence, reference metadata, creation time, channel/probe identifiers, wiring, and module configuration. Activation and reversion create recorded state changes and affect future samples only. Block activation during an experiment; background recording continues. Flag extrapolated corrected values outside each channel's accepted calibration range. Replacing probes, modules, or wiring requires reviewing/repeating calibration.

## Storage alerts and deletion

Measure free space on the actual database filesystem. Display database, WAL, and temporary export usage along with oldest retained sample. Default low-space warning is below 20 percent free and critical below 10 percent. Estimate remaining days only after observing sufficient positive disk growth; label the estimate uncertain. Do not assume the entire nominal 64 GB card is available.

Persist alert transitions when possible without generating repeated event spam. If writes fail, show logging failure through service health rather than relying solely on database writes. Continue live acquisition if possible, but do not present unsaved samples as saved. Keep any transient buffering bounded and record a gap when saving recovers. Never automatically delete measurements.

Clear logs offers a cutoff or all measurement history. Preview the affected timestamps, row count, and experiments; recommend downloading first and require typing DELETE. Revalidate the preview at execution. Block deletion intersecting an active experiment or an export in progress. Preserve calibration profiles, capture evidence, settings, and a deletion audit event. Explicitly identify partially deleted historical experiments.

Delete in bounded batches through the acquisition-owned maintenance path. Configure incremental vacuum for newly created databases and checkpoint/reclaim freed space gradually to avoid a full-database rewrite that needs large temporary space. Acquisition has priority over maintenance. Report progress and actual reclaimed space; deletion completion and physical space reclamation may occur at different times.

## Documentation and verification

Retain and link WIRING.md. Add setup and dependency instructions, service installation and boot behavior, LAN access, experiment operation, calibration guide, reference limitations, CSV schema, Colab example, storage cleanup, backup/restore, power-loss limitations, and troubleshooting. Document consistent SQLite backup rather than copying a live database file alone.

Use pytest for independent conversion reference cases, calibration fitting and invalid data, separate validation, profile immutability, SPI CS release on failure, experiment interruption/recovery, command idempotency, range boundaries/timezones, CSV completeness, deletion protections, and database recovery after process termination. Add a simulated sensor mode for UI/integration checks without hardware. Verify hardware separately with the existing scan, one module first, then all channels. Tests must never silently connect to live GPIO.

Acceptance requires background storage with no browser open; web Start/Stop affecting markers only; recovery preserving committed samples; independently validated per-channel calibration; matching History/CSV ranges; visible save failures; guarded cleanup preserving calibration; and usable in-app and Colab documentation.
