# RTD Logger

RTD Logger continuously records 16 configured PT100 channels (T01–T16) on a Raspberry Pi 3. One systemd service owns MAX31865/SPI acquisition and writes SQLite; a separate Dash web service reads that same database and queues operator commands. Browsing, closing a browser, or restarting the web service does not stop acquisition.

Start with [setup and service installation](docs/SETUP.md), then consult [wiring](WIRING.md), [calibration guidance](docs/CALIBRATION.md), [backup and recovery](docs/BACKUP-RECOVERY.md), and the [Google Colab CSV example](docs/COLAB.md). To move this installation to a Raspberry Pi 4 with 4 GB RAM, follow the [migration guide](docs/PI4-MIGRATION.md).

By default the database is `/var/lib/rtd-logger/rtd_logger.sqlite3`, and the web interface listens on port 8050. See `systemd/` for the service definitions. The current interface is intended for a trusted local LAN. It has no user authentication or TLS; do not expose it to the internet or an untrusted network.

## Data and measurement limits

Collection is continuous, whether or not an experiment marker is active. Start and stop controls label readings; they never pause recording. A sample cycle reads channels sequentially, so the 16 readings do not represent a simultaneous measurement. Stored timestamps are UTC and the interface uses Asia/Jakarta.

Calibration is a per-channel linear correction based on the original PT100 conversion. The guided procedure covers room temperature through **50 °C maximum**. Values outside each accepted fit range are extrapolations and flagged. Calibration agreement is relative to the manually entered reference thermometer, not a certification of absolute accuracy. Calibration cannot correct poor probe placement, bath gradients, wiring faults, or an unverified reference instrument.

CSV downloads contain one row per saved channel reading, including faults and empty experiment IDs for background logging. The columns are `timestamp_utc`, `timestamp_local`, `boot_id`, `cycle_id`, `sample_id`, `experiment_id`, `channel`, `temp_raw_c`, `temp_corrected_c`, `resistance_ohm`, `fault`, and `calibration_id`. Group rows by `cycle_id` to compare channels sampled in the same sequential acquisition cycle. `timestamp_local` and `timestamp_utc` remain per-channel reading times, since channels are read one after another. `temp_raw_c` is the uncalibrated Celsius conversion from RTD resistance; it is not raw ADC counts. Exports use complete saved rows and are not graph-downsampled.

The Live health line and `/healthz` report whether operating-system time synchronization is verified. An unverified clock marks health as degraded because recorded wall-clock timestamps may be inaccurate. On Raspberry Pi OS, check synchronization with `timedatectl show --property=NTPSynchronized --value`; `yes` confirms sync. After enabling or restoring network time, allow the Live warning to clear (the web service refreshes its cached check within 30 seconds).

The Hardware tab shows the saved MAX31865 configuration-register check separately from RTD input hints. `IC OK` confirms register communication in the configured mode; it does not prove cable continuity, correct probe wiring, or temperature accuracy. Resistance labels use a broad PT100 range and are advisory only.

SQLite commits each cycle with WAL and `synchronous=FULL`. A sudden power loss can discard the in-flight transaction; damage to an SD card or filesystem can still lose committed data. A reboot closes an active experiment at its last saved sample as interrupted, then starts logging under a new boot ID. Follow the recovery guide and keep off-device backups.
