import math
import sys
from types import SimpleNamespace

import pytest

from rtd_logger.sensor import Max31865, Max31865Bus, SensorReading, rtd_to_celsius


@pytest.mark.parametrize(
    ("resistance", "expected"),
    [
        (100.0, 0.0),
        (109.735, 25.0),
        (119.397, 50.0),
        (80.306, -50.0),
    ],
)
def test_pt100_reference_points(resistance, expected):
    assert rtd_to_celsius(resistance, 100.0) == pytest.approx(expected, abs=0.1)


@pytest.mark.parametrize("resistance,r0", [(0, 100), (-1, 100), (100, 0), (100, -1), (math.nan, 100), (100, math.inf)])
def test_invalid_resistance_or_nominal_is_rejected(resistance, r0):
    with pytest.raises(ValueError):
        rtd_to_celsius(resistance, r0)


def test_reading_record_shape():
    reading = SensorReading("T01", "2026-09-30T00:00:00+00:00", None, None, "NO DATA")
    assert reading.channel == "T01"
    assert reading.timestamp_utc.endswith("+00:00")
    assert reading.temperature_raw_c is None
    assert reading.resistance_ohm is None
    assert reading.fault == "NO DATA"


def test_bus_constructor_cleans_up_when_cs_claim_fails(monkeypatch):
    calls = []

    class FakeSpi:
        def open(self, bus, device):
            calls.append(("spi_open", bus, device))

        def close(self):
            calls.append(("spi_close",))

    gpio = SimpleNamespace(
        gpiochip_open=lambda chip: 7,
        gpio_claim_output=lambda handle, pin, level: (_ for _ in ()).throw(RuntimeError("claim failed")),
        gpiochip_close=lambda handle: calls.append(("gpio_close", handle)),
    )
    monkeypatch.setitem(sys.modules, "lgpio", gpio)
    monkeypatch.setitem(sys.modules, "spidev", SimpleNamespace(SpiDev=FakeSpi))

    with pytest.raises(RuntimeError, match="claim failed"):
        Max31865Bus([4], spi_bus=0, spi_dev=0)

    assert ("gpio_close", 7) in calls
    assert ("spi_close",) in calls


def test_zero_adc_read_returns_no_data_and_clears_present():
    class ZeroDataBus:
        def read(self, cs, reg, n=1):
            assert reg == 0x01
            assert n == 2
            return [0, 0]

    sensor = Max31865(ZeroDataBus(), "T01", 4, 3, 430.0, 100.0, True)
    sensor.present = True

    assert sensor.read() == (None, None, "NO DATA")
    assert sensor.present is False


@pytest.mark.parametrize(("value", "expected"), [(0xD1, "IC OK"), (0xD3, "IC OK"), (0x00, "CHECK FAILED")])
def test_ic_check_compares_config_without_writing(value, expected):
    calls = []

    class Bus:
        def read(self, cs, reg, n=1):
            calls.append(("read", cs, reg, n))
            return [value]

        def write(self, *args):
            calls.append(("write", args))

    sensor = Max31865(Bus(), "T01", 4, 3, 430.0, 100.0, True)
    assert sensor.check_ic() == expected
    assert calls == [("read", 4, 0x00, 1)]


def test_ic_check_reports_bus_exception():
    class Bus:
        def read(self, *args):
            raise OSError("SPI failed")

    sensor = Max31865(Bus(), "T01", 4, 3, 430.0, 100.0, True)
    assert sensor.check_ic() == "BUS ERROR"
