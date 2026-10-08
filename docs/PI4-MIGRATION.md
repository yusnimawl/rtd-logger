# Move to Raspberry Pi 4 (4 GB)

GitHub transfers the source code and documentation. The virtual environment,
measurement databases, CSV exports, logs, and local settings are excluded from
Git. Recreate the virtual environment on the new Pi and transfer data separately.
The existing systemd units expect the username `pi` and project directory
`/home/pi/rtd_logger`.

## Get the source

Install Raspberry Pi OS (64-bit) on the Pi 4 and create the `pi` account. On the
new Pi, install Git and clone the repository:

```bash
sudo apt update
sudo apt install git
git clone https://github.com/yusnimawl/rtd-logger.git /home/pi/rtd_logger
cd /home/pi/rtd_logger
```

For a private repository, authenticate with GitHub first. One option is the
GitHub CLI:

```bash
sudo apt install gh
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git
```

Run these authentication commands before `git clone`. Do not put access tokens
in the clone URL or save credentials in the repository.

Follow [SETUP.md](SETUP.md) to install dependencies, create a fresh `.venv`,
enable SPI, and configure GPIO/SPI access. Complete the data transfer below
before enabling the services if you want to retain the old database.

## Transfer existing measurements and settings

On the old Pi, create a consistent SQLite backup using the online backup
procedure in [BACKUP-RECOVERY.md](BACKUP-RECOVERY.md). Transfer the verified
backup to the new Pi using SCP, a USB drive, or another off-device destination.
Copy `/etc/rtd-logger.env` separately if it exists; review it for settings that
need to change. The database contains saved experiments and calibration records.

For a new installation with no live database, restore the verified backup
(replace `/path/to/verified-backup.sqlite3` with the transferred file):

```bash
sudo systemctl stop rtd-web.service rtd-acquisition.service
sudo install -d -o pi -g pi -m 0750 /var/lib/rtd-logger
sudo install -o pi -g pi -m 0640 /path/to/verified-backup.sqlite3 /var/lib/rtd-logger/rtd_logger.sqlite3
sudo -u pi sqlite3 /var/lib/rtd-logger/rtd_logger.sqlite3 'PRAGMA integrity_check;'
```

If the units have not been installed yet, the stop command reports that they
are not loaded; continue with restoration. The integrity check must return
`ok`. If the new Pi already has a live database, use the complete restore
procedure in [BACKUP-RECOVERY.md](BACKUP-RECOVERY.md) to preserve it and its
sidecars before restoring.

Shut down and disconnect power before moving the MAX31865 wiring. Follow
[WIRING.md](../WIRING.md) and preserve the documented BCM pin assignments.
Install and enable the two systemd services as described in [SETUP.md](SETUP.md).

## Check the new installation

```bash
systemctl is-active rtd-acquisition.service rtd-web.service
timedatectl show --property=NTPSynchronized --value
curl http://localhost:8050/healthz
free -h
```

Confirm that both services are active, time synchronization reports `yes`, and
the dashboard shows fresh readings and channel status. Open
`http://<new-pi-address>:8050/` from the local network. Hardware operation and
memory use must be checked on the new Pi; preparing the repository does not
validate the Pi 4 deployment.

## Get later code updates

```bash
cd /home/pi/rtd_logger
git pull --ff-only
.venv/bin/python -m pip install -r requirements.txt
sudo systemctl restart rtd-acquisition.service rtd-web.service
```

Restarting acquisition interrupts collection briefly. Back up the database
before upgrading and choose an appropriate maintenance time.
