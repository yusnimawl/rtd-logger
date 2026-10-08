"""Per-channel linear calibration fitting and evidence records."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
import math


@dataclass(frozen=True)
class CalibrationPoint:
    channel: str
    original_c: float
    reference_c: float
    capture_utc: str


@dataclass(frozen=True)
class CalibrationFit:
    a: float
    b: float
    residuals_c: tuple[float, ...]
    rmse_c: float
    max_abs_residual_c: float
    min_c: float
    max_c: float


@dataclass(frozen=True)
class CalibrationCapture:
    capture_id: str
    created_utc: str
    age_s: float
    readings: dict[str, dict]


def fit_linear(points: Sequence[CalibrationPoint]) -> CalibrationFit:
    """Fit corrected = a*original+b for one channel's accepted fit points."""
    if isinstance(points, (str, bytes)):
        raise TypeError("points must be a sequence of calibration points")
    accepted = []
    channels = set()
    for point in points:
        channel = getattr(point, "channel", None)
        if not isinstance(channel, str) or not channel.strip():
            raise ValueError("each calibration point needs a channel")
        channels.add(channel)
        if getattr(point, "fault", ""):
            continue
        if getattr(point, "excluded", False):
            continue
        try:
            x, y = float(point.original_c), float(point.reference_c)
        except (TypeError, ValueError, OverflowError, AttributeError) as exc:
            raise ValueError("calibration values must be finite numbers") from exc
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError("calibration values must be finite numbers")
        accepted.append((x, y))
    if len(channels) > 1:
        raise ValueError("fit_linear accepts points for one channel at a time")
    if len({x for x, _ in accepted}) != len(accepted):
        raise ValueError("duplicate original temperatures are not allowed")
    if len({x for x, _ in accepted}) < 3:
        raise ValueError("at least three distinct original temperatures are required")
    xs = [x for x, _ in accepted]
    ys = [y for _, y in accepted]
    xmean, ymean = math.fsum(xs) / len(xs), math.fsum(ys) / len(ys)
    sxx = math.fsum((x - xmean) ** 2 for x in xs)
    syy = math.fsum((y - ymean) ** 2 for y in ys)
    if sxx == 0 or not math.isfinite(sxx) or not math.isfinite(syy):
        raise ValueError("calibration fit is ill-conditioned")
    # Reject machine-scale temperature spans, where tiny measurement noise would
    # dominate the fitted slope. Range remains user-dependent but should be usable.
    span = max(xs) - min(xs)
    scale = max(1.0, max(abs(x) for x in xs))
    if span <= math.ulp(scale) * 32:
        raise ValueError("calibration fit is ill-conditioned")
    a = math.fsum((x - xmean) * (y - ymean) for x, y in accepted) / sxx
    b = ymean - a * xmean
    if not math.isfinite(a) or not math.isfinite(b):
        raise ValueError("calibration fit produced nonfinite coefficients")
    residuals = tuple((a * x + b) - y for x, y in accepted)
    if not all(math.isfinite(value) for value in residuals):
        raise ValueError("calibration fit produced nonfinite residuals")
    rmse = math.sqrt(math.fsum(value * value for value in residuals) / len(residuals))
    return CalibrationFit(a, b, residuals, rmse, max(map(abs, residuals)), min(xs), max(xs))


def corrected_value(original_c: float, fit: CalibrationFit) -> tuple[float, bool]:
    """Return corrected value and whether it lies outside the fit range."""
    original = float(original_c)
    if not math.isfinite(original):
        raise ValueError("original temperature must be finite")
    value = fit.a * original + fit.b
    if not math.isfinite(value):
        raise ValueError("corrected temperature is nonfinite")
    return value, original < fit.min_c or original > fit.max_c
