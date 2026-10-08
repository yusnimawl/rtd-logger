"""Command-line service entry point for continuous hardware acquisition.

The hardware factory is created only in hardware mode. Setting RTD_SIMULATED=1
uses deterministic T01--T16 sensors and never imports lgpio or spidev.
"""
from __future__ import annotations

import json
import logging
import math
import os
import signal
import threading

from .acquisition import run_acquisition

DEFAULT_DATABASE = "/var/lib/rtd-logger/rtd_logger.sqlite3"
logger = logging.getLogger("rtd_logger.acquisition")


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _positive_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return value


def _hardware_factory():
    """Build all configured channels using the legacy script's canonical BCM map."""
    # Importing max31865_logger is safe: it defines CHANNELS but initializes no
    # GPIO/SPI objects until its CLI is called. This avoids a second CS map.
    from max31865_logger import CHANNELS, DEFAULT_R0, DEFAULT_RREF, DEFAULT_WIRES
    from .sensor import Max31865, Max31865Bus

    wires = int(os.environ.get("RTD_WIRES", str(DEFAULT_WIRES)))
    if wires not in (2, 3, 4):
        raise ValueError("RTD_WIRES must be 2, 3, or 4")
    rref = _positive_float("RTD_RREF_OHM", DEFAULT_RREF)
    r0 = _positive_float("RTD_R0_OHM", DEFAULT_R0)
    filter_50hz = _bool_env("RTD_FILTER_50HZ", True)
    spi_bus = int(os.environ.get("RTD_SPI_BUS", "0"))
    spi_dev = int(os.environ.get("RTD_SPI_DEVICE", "0"))
    speed_hz = int(os.environ.get("RTD_SPI_SPEED_HZ", "500000"))
    if spi_bus < 0 or spi_dev < 0 or speed_hz <= 0:
        raise ValueError("RTD_SPI_BUS and RTD_SPI_DEVICE must be nonnegative and RTD_SPI_SPEED_HZ positive")

    overrides_text = os.environ.get("RTD_CHANNEL_OVERRIDES", "{}")
    try:
        overrides = json.loads(overrides_text)
    except json.JSONDecodeError as exc:
        raise ValueError("RTD_CHANNEL_OVERRIDES must be a JSON object") from exc
    if not isinstance(overrides, dict):
        raise ValueError("RTD_CHANNEL_OVERRIDES must be a JSON object")
    configured_names = {channel["name"] for channel in CHANNELS}
    unknown = set(overrides) - configured_names
    if unknown:
        raise ValueError(f"RTD_CHANNEL_OVERRIDES has unknown channel(s): {', '.join(sorted(unknown))}")

    normalized = []
    for channel in CHANNELS:
        name = channel["name"]
        override = overrides.get(name, {})
        if not isinstance(override, dict) or set(override) - {"wires", "rref_ohm", "r0_ohm", "filter_50hz"}:
            raise ValueError(f"override for {name} may contain only wires, rref_ohm, r0_ohm, filter_50hz")
        channel_wires = int(override.get("wires", channel.get("wires", wires)))
        if channel_wires not in (2, 3, 4):
            raise ValueError(f"{name} wires must be 2, 3, or 4")
        channel_rref = float(override.get("rref_ohm", channel.get("rref", rref)))
        channel_r0 = float(override.get("r0_ohm", channel.get("r0", r0)))
        if not all(math.isfinite(x) and x > 0 for x in (channel_rref, channel_r0)):
            raise ValueError(f"{name} rref_ohm and r0_ohm must be finite positive numbers")
        channel_filter = override.get("filter_50hz", filter_50hz)
        if not isinstance(channel_filter, bool):
            raise ValueError(f"{name} filter_50hz must be true or false")
        normalized.append((name, channel["cs"], channel_wires, channel_rref, channel_r0, channel_filter))

    def create_sensors():
        bus = Max31865Bus([row[1] for row in normalized], spi_bus=spi_bus, spi_dev=spi_dev, speed_hz=speed_hz)
        sensors = []
        try:
            for name, cs, channel_wires, channel_rref, channel_r0, channel_filter in normalized:
                sensor = Max31865(bus, name, cs, channel_wires, channel_rref, channel_r0, channel_filter)
                sensors.append(sensor)
            # All sensors share the bus; close it once after the final sensor.
            sensors[-1].close = bus.close
            return sensors
        except BaseException:
            bus.close()
            raise

    return create_sensors


def _simulated_factory():
    from .sensor import rtd_to_celsius
    from max31865_logger import CHANNELS

    try:
        start_c = float(os.environ.get("RTD_SIM_START_C", "20"))
        step_c = float(os.environ.get("RTD_SIM_STEP_C", "0.025"))
    except ValueError as exc:
        raise ValueError("RTD_SIM_START_C and RTD_SIM_STEP_C must be finite numbers") from exc
    if not math.isfinite(start_c) or not math.isfinite(step_c) or step_c < 0:
        raise ValueError("RTD_SIM_START_C and RTD_SIM_STEP_C must be finite; step must be nonnegative")
    # A bounded triangle wave keeps long-running service demos realistic and
    # avoids values drifting beyond the calibration range over time.
    class ContinuousSimulatedSensor:
        def __init__(self, name, offset):
            self.name = name
            self.offset = offset
            self._index = 0

        def read(self):
            phase = self._index % 400
            delta = phase if phase <= 200 else 400 - phase
            temperature = start_c + self.offset + step_c * delta
            resistance = 100.0 * (1 + 3.9083e-3 * temperature - 5.775e-7 * temperature * temperature)
            self._index += 1
            return rtd_to_celsius(resistance, 100.0), resistance, ""

    return lambda: [ContinuousSimulatedSensor(row["name"], index * 0.01)
                    for index, row in enumerate(CHANNELS)]


def main() -> None:
    logging.basicConfig(level=os.environ.get("RTD_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        interval_s = _positive_float("RTD_INTERVAL_SECONDS", 1.0)
        database_path = os.environ.get("RTD_DATABASE", DEFAULT_DATABASE)
        simulated = _bool_env("RTD_SIMULATED", False)
        factory = _simulated_factory() if simulated else _hardware_factory()
    except (ValueError, TypeError) as exc:
        raise SystemExit(str(exc)) from exc

    stop_event = threading.Event()
    def request_stop(signum, _frame):
        logger.info("received signal %s; stopping after current cycle", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    logger.info("starting %s acquisition with database %s", "simulated" if simulated else "hardware", database_path)
    run_acquisition(database_path, factory, stop_event, interval_s=interval_s)


if __name__ == "__main__":
    main()
