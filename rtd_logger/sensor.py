"""MAX31865 measurement primitives. Hardware modules load only on bus creation."""

from dataclasses import dataclass
import math

# MAX31865 registers / bits
REG_CONFIG = 0x00
REG_RTD_MSB = 0x01
REG_FAULT = 0x07
CFG_VBIAS = 0x80
CFG_AUTO = 0x40
CFG_3WIRE = 0x10
CFG_FAULT_CLEAR = 0x02
CFG_FILT50HZ = 0x01

FAULT_BITS = {
    0x80: "RTD high threshold",
    0x40: "RTD low threshold",
    0x20: "REFIN- > 0.85*Vbias",
    0x10: "REFIN- < 0.85*Vbias (FORCE- open)",
    0x08: "RTDIN- < 0.85*Vbias (FORCE- open)",
    0x04: "Over/under voltage",
}

CVD_A = 3.9083e-3
CVD_B = -5.775e-7


@dataclass(frozen=True)
class SensorReading:
    channel: str
    timestamp_utc: str
    temperature_raw_c: float | None
    resistance_ohm: float | None
    fault: str
    ic_status: str = "UNKNOWN"


def rtd_to_celsius(resistance_ohm: float, r0_ohm: float) -> float:
    """Convert RTD resistance to Celsius using the IEC 60751 CVD relation."""
    try:
        resistance = float(resistance_ohm)
        r0 = float(r0_ohm)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("resistance and r0 must be finite positive numbers") from exc
    if not math.isfinite(resistance) or not math.isfinite(r0) or resistance <= 0 or r0 <= 0:
        raise ValueError("resistance and r0 must be finite positive numbers")
    z1 = -CVD_A
    z2 = CVD_A * CVD_A - 4 * CVD_B
    z3 = 4 * CVD_B / r0
    z4 = 2 * CVD_B
    discriminant = z2 + z3 * resistance
    if discriminant < 0:
        raise ValueError("resistance is outside the supported conversion range")
    t = (math.sqrt(discriminant) + z1) / z4
    if t >= 0:
        return t
    # Below 0 °C: polynomial fit, normalised to PT100 (retains legacy behavior).
    r = resistance / r0 * 100.0
    rpoly = r
    t = -242.02
    t += 2.2228 * rpoly
    rpoly *= r
    t += 2.5859e-3 * rpoly
    rpoly *= r
    t -= 4.8260e-6 * rpoly
    rpoly *= r
    t -= 2.8183e-8 * rpoly
    rpoly *= r
    t += 1.5243e-10 * rpoly
    return t


class Max31865Bus:
    """Shared SPI bus + manually driven chip selects."""

    def __init__(self, cs_pins, spi_bus=0, spi_dev=0, speed_hz=500_000):
        # Deferred imports keep package imports safe on non-Pi hosts and in tests.
        import lgpio
        import spidev

        self._lgpio = lgpio
        self.spi = spidev.SpiDev()
        self.gpio = None
        try:
            self.spi.open(spi_bus, spi_dev)  # hardware CE0 toggles too but is not wired
            self.spi.max_speed_hz = speed_hz
            self.spi.mode = 1
            self.gpio = lgpio.gpiochip_open(0)
            for pin in cs_pins:
                lgpio.gpio_claim_output(self.gpio, pin, 1)
        except BaseException:
            # Construction can fail after opening either resource or claiming
            # some pins. Release everything acquired while preserving the cause.
            if self.gpio is not None:
                try:
                    lgpio.gpiochip_close(self.gpio)
                except Exception:
                    pass
            try:
                self.spi.close()
            except Exception:
                pass
            raise

    def close(self):
        try:
            self.spi.close()
        finally:
            self._lgpio.gpiochip_close(self.gpio)

    def _xfer(self, cs, data):
        self._lgpio.gpio_write(self.gpio, cs, 0)
        try:
            return self.spi.xfer2(data)
        finally:
            self._lgpio.gpio_write(self.gpio, cs, 1)

    def read(self, cs, reg, n=1):
        return self._xfer(cs, [reg & 0x7F] + [0x00] * n)[1:]

    def write(self, cs, reg, value):
        self._xfer(cs, [reg | 0x80, value & 0xFF])


class Max31865:
    def __init__(self, bus, name, cs, wires, rref, r0, filter_50hz):
        self.bus, self.name, self.cs = bus, name, cs
        self.wires, self.rref, self.r0 = wires, rref, r0
        self.config = CFG_VBIAS | CFG_AUTO
        if wires == 3:
            self.config |= CFG_3WIRE
        if filter_50hz:
            self.config |= CFG_FILT50HZ
        self.present = False

    def begin(self):
        self.bus.write(self.cs, REG_CONFIG, self.config & ~CFG_AUTO)
        self.bus.write(self.cs, REG_CONFIG, self.config | CFG_FAULT_CLEAR)
        readback = self.bus.read(self.cs, REG_CONFIG)[0]
        self.present = (readback & ~CFG_FAULT_CLEAR) == self.config
        return self.present

    def check_ic(self) -> str:
        """Check MAX31865 config-register communication without writing registers."""
        try:
            readback = self.bus.read(self.cs, REG_CONFIG)[0]
        except Exception:
            return "BUS ERROR"
        return "IC OK" if (readback & ~CFG_FAULT_CLEAR) == self.config else "CHECK FAILED"

    def read(self):
        """Return (temperature C, resistance ohm, fault text). Values are None on error."""
        if not self.present and not self.begin():
            return None, None, "NOT FOUND"
        msb, lsb = self.bus.read(self.cs, REG_RTD_MSB, 2)
        raw = (msb << 8) | lsb
        if raw & 0x01:
            fault = self.bus.read(self.cs, REG_FAULT)[0]
            self.bus.write(self.cs, REG_CONFIG, self.config | CFG_FAULT_CLEAR)
            text = ", ".join(t for bit, t in FAULT_BITS.items() if fault & bit)
            return None, None, f"FAULT 0x{fault:02X} {text}"
        raw >>= 1
        if raw == 0:
            self.present = False
            return None, None, "NO DATA"
        resistance = raw * self.rref / 32768.0
        return rtd_to_celsius(resistance, self.r0), resistance, ""
