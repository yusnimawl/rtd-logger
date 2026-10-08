"""Deterministic sensors for development without importing GPIO or SPI modules."""
from __future__ import annotations

from .sensor import rtd_to_celsius


class SimulatedSensor:
    def __init__(self, name: str, *, reads: int = 5, start_c: float = 20.0, step_c: float = 0.25,
                 rref_ohm: float = 430.0, r0_ohm: float = 100.0):
        if reads < 0:
            raise ValueError("reads must be nonnegative")
        self.name = name
        self.reads_remaining = reads
        self.start_c, self.step_c = float(start_c), float(step_c)
        self.rref_ohm, self.r0_ohm = float(rref_ohm), float(r0_ohm)
        self._index = 0

    def read(self):
        if self.reads_remaining == 0:
            return None, None, "SIMULATION COMPLETE"
        temperature = self.start_c + self.step_c * self._index
        resistance = self.r0_ohm * (1 + 3.9083e-3 * temperature - 5.775e-7 * temperature * temperature)
        self._index += 1
        self.reads_remaining -= 1
        return rtd_to_celsius(resistance, self.r0_ohm), resistance, ""


def sensor_factory(channels: int = 16, *, reads: int = 5, start_c: float = 20.0, step_c: float = 0.25):
    """Return a zero-argument factory creating ``channels`` bounded fake sensors."""
    if channels < 0:
        raise ValueError("channels must be nonnegative")
    return lambda: [SimulatedSensor(f"CH{i + 1}", reads=reads, start_c=start_c + i * 0.01,
                                    step_c=step_c) for i in range(channels)]
