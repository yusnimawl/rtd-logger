# Backup and recovery

The live database is `/var/lib/rtd-logger/rtd_logger.sqlite3`; SQLite may also have `-wal` and `-shm` sidecars while services are running. Do not copy only the main database file while WAL is active. Use SQLite's online backup API to obtain a transactionally consistent standalone copy.

## Online backup

Run this as `pi` or with `sudo -u pi` and choose an off-device destination with enough free space:

```bash
sudo -u pi /home/pi/rtd_logger/.venv/bin/python - /var/lib/rtd-logger/rtd_logger.sqlite3 /mnt/backup/rtd_logger-$(date -u +%Y%m%dT%H%M%SZ).sqlite3 <<'PY'
import sqlite3
import sys

source_path, destination_path = sys.argv[1:]
source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
destination = sqlite3.connect(destination_path)
try:
    source.backup(destination, pages=256, sleep=0.1)
    result = destination.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"backup integrity check failed: {result}")
finally:
    destination.close()
    source.close()
PY
```

Keep copies on a different physical device, protect them from unauthorized access, and periodically verify a copy by running `sqlite3 <backup-file> 'PRAGMA integrity_check;'`. A backup is only useful if its storage survives the same power, card, or filesystem failure as the Pi.

## Reboot and power-loss recovery

Both units are enabled to start at boot. After a reboot, acquisition marks any open experiment interrupted at its last committed sample, starts a new boot ID, and resumes background logging. The recorded last sample is the last known saved point; it is not an estimate of the actual outage time. Check the service status and journal, live heartbeat, channel faults, and storage health. Set the Pi clock using network time where available; while wall time is unsynchronized timestamps may be inaccurate even though boot/sample ordering is preserved.

SQLite commits each cycle in WAL mode with full synchronous writes. A power cut can discard a transaction that was in flight, and the SD card/filesystem can still be damaged. After an unclean shutdown, check:

```bash
sudo systemctl status rtd-acquisition.service rtd-web.service
sudo journalctl -b -u rtd-acquisition.service
sqlite3 /var/lib/rtd-logger/rtd_logger.sqlite3 'PRAGMA integrity_check;'
```

If integrity check does not return `ok`, stop both services, preserve a copy of the database and sidecars for diagnosis, then restore a verified backup. Do not delete or overwrite the only copy of a damaged database.

## Restore a verified backup

Stop writers before replacing the live DB. Move the entire live directory, including any `-wal`/`-shm` files, aside first. This preserves the old files for diagnosis and ensures sidecars from the old database cannot be applied to the restored standalone backup. Restore from a consistent backup, then set owner and permissions before starting services:

```bash
sudo systemctl stop rtd-web.service rtd-acquisition.service
sudo mv /var/lib/rtd-logger "/var/lib/rtd-logger.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -o pi -g pi -m 0750 /var/lib/rtd-logger
sudo install -o pi -g pi -m 0640 /mnt/backup/rtd_logger-verified.sqlite3 /var/lib/rtd-logger/rtd_logger.sqlite3
sudo -u pi sqlite3 /var/lib/rtd-logger/rtd_logger.sqlite3 'PRAGMA integrity_check;'
sudo systemctl start rtd-acquisition.service rtd-web.service
```

Do not restore old `-wal`/`-shm` files alongside a standalone backup. The moved directory contains the pre-restore files; retain it until the restored services and data have been checked. If restoring to another path, update `RTD_DATABASE` in `/etc/rtd-logger.env` consistently for both services. The units run as `pi`; the database directory must remain writable by `pi:pi`.
