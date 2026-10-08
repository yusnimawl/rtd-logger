"""Cached checks for operating-system wall-clock synchronization."""
from __future__ import annotations

from pathlib import Path
import subprocess
import time
from typing import Callable


class ClockSyncChecker:
    """Check systemd's sync marker and timedatectl, caching the result briefly.

    Web callbacks run once per second, so external status checks are limited to
    one per cache interval. The systemd marker is preferred because it avoids
    starting a process on the common path.
    """

    def __init__(self, *, marker_path="/run/systemd/timesync/synchronized",
                 cache_seconds: float = 30.0, monotonic: Callable[[], float] = time.monotonic,
                 run: Callable = subprocess.run):
        self.marker_path = Path(marker_path)
        self.cache_seconds = cache_seconds
        self.monotonic = monotonic
        self.run = run
        self._checked_at = None
        self._synchronized = False

    def is_synchronized(self) -> bool:
        now = self.monotonic()
        if self._checked_at is not None and now - self._checked_at < self.cache_seconds:
            return self._synchronized
        self._checked_at = now
        try:
            if self.marker_path.exists():
                self._synchronized = True
                return True
        except OSError:
            pass
        try:
            result = self.run(["timedatectl", "show", "--property=NTPSynchronized", "--value"],
                              check=False, capture_output=True, text=True, timeout=1.0)
            self._synchronized = result.returncode == 0 and result.stdout.strip().lower() == "yes"
        except (OSError, subprocess.SubprocessError):
            self._synchronized = False
        return self._synchronized


_system_clock = ClockSyncChecker()


def clock_is_synchronized() -> bool:
    """Return the cached OS synchronization state for the system clock."""
    return _system_clock.is_synchronized()
