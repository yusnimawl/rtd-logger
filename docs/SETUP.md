# Raspberry Pi setup

These instructions install the two systemd services as user `pi`. Both services share `/var/lib/rtd-logger/rtd_logger.sqlite3`. The units use systemd `StateDirectory` provisioning and `UMask=0007`; systemd creates `/var/lib/rtd-logger` owned by `pi:pi` with mode 0750. Do not run either application as root.

## Install dependencies

Use Raspberry Pi OS on the Pi 3. From the project checkout at `/home/pi/rtd_logger`:

```bash
sudo apt update
sudo apt install python3-venv python3-pip python3-lgpio python3-spidev sqlite3
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

The venv can see the OS-provided GPIO and SPI bindings. Dash and Plotly are installed from `requirements.txt`. Add the `pi` account to the GPIO and SPI groups so it can claim the pins and open `/dev/spidev0.0`:

```bash
sudo usermod -aG gpio,spi pi
```

For development or to run the hardware-mocked test suite, install `requirements-dev.txt` instead of `requirements.txt`; it includes pytest. Tests never open the live GPIO/SPI bus:

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Log out and back in (or reboot) for the group change to take effect. Enable SPI with `sudo raspi-config` → Interface Options → SPI → Enable, then reboot if prompted. Confirm `/dev/spidev0.0` exists. Read [WIRING.md](../WIRING.md) before connecting modules. The Pi header pins use 3.3 V logic; the 16 boards share SPI0 and each has its own software-driven BCM chip select. Leave CE0/CE1 disconnected from the modules.

## Configure the services

The checked-in unit files expect the checkout and venv to remain at `/home/pi/rtd_logger`. Put local settings in `/etc/rtd-logger.env` (optional):

```ini
RTD_DATABASE=/var/lib/rtd-logger/rtd_logger.sqlite3
RTD_INTERVAL_SECONDS=1
RTD_WIRES=3
RTD_RREF_OHM=430
RTD_R0_OHM=100
RTD_FILTER_50HZ=true
RTD_SPI_BUS=0
RTD_SPI_DEVICE=0
RTD_SPI_SPEED_HZ=500000
RTD_HOST=0.0.0.0
RTD_PORT=8050
```

The hardware defaults are 3-wire, PT100 (`r0=100 Ω`), and 430 Ω reference resistor. Verify the reference resistor installed on each MAX31865 board. Global hardware settings can be overridden per channel through `RTD_CHANNEL_OVERRIDES`, a JSON object keyed by T01…T16. For example:

```ini
RTD_CHANNEL_OVERRIDES={"T03":{"rref_ohm":431.2},"T04":{"wires":4,"r0_ohm":100}}
```

Allowed per-channel fields are `wires`, `rref_ohm`, `r0_ohm`, and `filter_50hz`. CS assignments always come from `max31865_logger.py`'s `CHANNELS` list and cannot be changed by the override. Use values that match the physical board and wiring. Environment files are shell-like `KEY=value` files read by systemd; quote JSON if your editor or systemd version requires it. Keep local changes out of source control.

Install and enable both units:

```bash
sudo install -m 0644 systemd/rtd-acquisition.service /etc/systemd/system/
sudo install -m 0644 systemd/rtd-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rtd-acquisition.service rtd-web.service
```

From a device on the same LAN, open `http://<pi-address>:8050/`. The interface binds to all network interfaces so LAN devices can reach it. There is no login or TLS. Keep the Pi on a trusted private LAN, use router/firewall rules to restrict access, and do not port-forward 8050 to the internet.

## Operate and check service health

```bash
sudo systemctl status rtd-acquisition.service rtd-web.service
sudo journalctl -u rtd-acquisition.service -f
sudo journalctl -u rtd-web.service -f
sudo systemctl restart rtd-web.service
```

Restarting `rtd-web.service` does not interrupt acquisition. To apply changed hardware parameters, restart acquisition; the service releases GPIO/SPI when stopped and reconstructs all channel readers on start:

```bash
sudo systemctl restart rtd-acquisition.service
```

Use simulation without touching GPIO/SPI by setting `RTD_SIMULATED=true` in `/etc/rtd-logger.env`, then starting acquisition. It creates synthetic readings for T01–T16 in the normal database, so use a separate database path if you need to preserve a real dataset. Remove the setting and restart acquisition for hardware mode. Simulation readings are not physical measurements and should not be used for calibration.

To stop collection deliberately, stop the acquisition unit. Systemd sends SIGTERM; it completes the current channel cycle, closes resources, and records the run stop. Re-enable or start the service to resume collection. Inspect the live page for heartbeat/save health and per-channel fault strings. `NOT FOUND`, RTD faults, stale heartbeats, or a full disk should be investigated using the wiring guide, journal, and recovery notes.

The Live health line warns when operating-system time synchronization has not been confirmed, and `/healthz` includes `clock_unverified`. Check the Pi with:

```bash
timedatectl show --property=NTPSynchronized --value
```

`yes` confirms synchronization. Confirm network time is enabled and available if it reports `no`; the Live warning refreshes within 30 seconds after the system clock synchronizes. Timestamps written while the clock is unverified may be inaccurate.

See [backup and recovery](BACKUP-RECOVERY.md) for consistent live backups, restoring after reboot or power loss, and storage precautions.
