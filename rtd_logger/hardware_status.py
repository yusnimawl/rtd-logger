"""Pure helpers for conservative RTD input status labels."""
import math


def classify_rtd_input(reading, minimum_ohm: float = 90.0, maximum_ohm: float = 130.0) -> str:
    """Return an advisory RTD input label without treating it as calibration evidence."""
    if reading.get("ic_status", "UNKNOWN") != "IC OK":
        return "cannot assess RTD input: IC status is " + str(reading.get("ic_status", "UNKNOWN"))
    fault = str(reading.get("fault") or "")
    if fault.startswith("FAULT") or fault in {"NO DATA", "NOT FOUND"}:
        return fault
    resistance = reading.get("resistance_ohm")
    if resistance is None:
        return "no RTD reading"
    try:
        resistance = float(resistance)
    except (TypeError, ValueError, OverflowError):
        return "no RTD reading"
    if not math.isfinite(resistance):
        return "no RTD reading"
    if not minimum_ohm <= resistance <= maximum_ohm:
        return "outside expected PT100 range — probe absent, wiring, or module configuration may need checking"
    return "electrically plausible (advisory)"
