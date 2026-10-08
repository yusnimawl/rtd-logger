#!/usr/bin/env python3
"""
16-channel MAX31865 RTD logger for Raspberry Pi 3.

All modules share SPI0 (SCLK=GPIO11, MOSI=GPIO10, MISO=GPIO9).
Each module gets its own chip-select GPIO, driven manually with lgpio.

Usage:
    python3 max31865_logger.py                 # live table, log to CSV every 1 s
    python3 max31865_logger.py -i 5            # every 5 s
    python3 max31865_logger.py --plain         # one line per sample (good for piping / nohup)
    python3 max31865_logger.py --scan          # check which modules respond, then exit
"""

import argparse
import csv
import os
import sys
import time
from datetime import datetime

from rtd_logger.sensor import Max31865, Max31865Bus, rtd_to_celsius

# ---------------------------------------------------------------------------
# Channel configuration: edit names / CS pins / wiring per channel here.
#   cs    : BCM GPIO number used as chip select for that module
#   wires : 2, 3 or 4 (must match the solder jumpers on the board)
#   rref  : reference resistor on the board (430 for Adafruit PT100, 4300 for PT1000)
#   r0    : RTD nominal resistance at 0 °C (100 for PT100, 1000 for PT1000)
# ---------------------------------------------------------------------------
DEFAULT_WIRES = 3
DEFAULT_RREF = 430.0
DEFAULT_R0 = 100.0

CHANNELS = [
    {"name": "T01", "cs": 4},
    {"name": "T02", "cs": 5},
    {"name": "T03", "cs": 6},
    {"name": "T04", "cs": 12},
    {"name": "T05", "cs": 13},
    {"name": "T06", "cs": 16},
    {"name": "T07", "cs": 17},
    {"name": "T08", "cs": 19},
    {"name": "T09", "cs": 20},
    {"name": "T10", "cs": 21},
    {"name": "T11", "cs": 22},
    {"name": "T12", "cs": 23},
    {"name": "T13", "cs": 24},
    {"name": "T14", "cs": 25},
    {"name": "T15", "cs": 26},
    {"name": "T16", "cs": 27},
]

def parse_args():
    p = argparse.ArgumentParser(description="16x MAX31865 RTD logger")
    p.add_argument("-i", "--interval", type=float, default=1.0, help="seconds between samples (default 1)")
    p.add_argument("-o", "--csv", default=None, help="CSV file (default: ~/rtd_logger/logs/rtd_YYYYmmdd_HHMMSS.csv)")
    p.add_argument("--no-csv", action="store_true", help="do not write a CSV file")
    p.add_argument("--wires", type=int, choices=(2, 3, 4), default=DEFAULT_WIRES)
    p.add_argument("--rref", type=float, default=DEFAULT_RREF, help="reference resistor ohms (430 or 4300)")
    p.add_argument("--r0", type=float, default=DEFAULT_R0, help="RTD nominal ohms (100 or 1000)")
    p.add_argument("--60hz", dest="hz60", action="store_true", help="use 60 Hz mains filter (default 50 Hz)")
    p.add_argument("--speed", type=int, default=500_000, help="SPI clock Hz (default 500000)")
    p.add_argument("--plain", action="store_true", help="print one line per sample instead of a live table")
    p.add_argument("--scan", action="store_true", help="check which modules respond and exit")
    return p.parse_args()


def main():
    args = parse_args()
    bus = Max31865Bus([c["cs"] for c in CHANNELS], speed_hz=args.speed)
    sensors = [
        Max31865(
            bus, c["name"], c["cs"],
            c.get("wires", args.wires), c.get("rref", args.rref), c.get("r0", args.r0),
            filter_50hz=not args.hz60,
        )
        for c in CHANNELS
    ]

    try:
        for s in sensors:
            s.begin()
        time.sleep(0.1)  # let the first auto conversion finish

        if args.scan:
            for s in sensors:
                t, r, err = s.read()
                state = f"OK   {t:8.2f} °C  {r:8.2f} Ω" if err == "" else err
                print(f"{s.name}  CS=GPIO{s.cs:<2}  {state}")
            return

        writer = f = None
        if not args.no_csv:
            path = args.csv or os.path.expanduser(
                f"~/rtd_logger/logs/rtd_{datetime.now():%Y%m%d_%H%M%S}.csv")
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            new_file = not os.path.exists(path)
            f = open(path, "a", newline="")
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["timestamp"] + [s.name for s in sensors])
            print(f"Logging to {path}  (Ctrl+C to stop)")

        next_t = time.monotonic()
        while True:
            ts = datetime.now().isoformat(timespec="seconds")
            results = [s.read() for s in sensors]

            if writer:
                writer.writerow([ts] + ["" if t is None else f"{t:.2f}" for t, _, _ in results])
                f.flush()

            if args.plain:
                print(ts, " ".join(
                    f"{s.name}={t:.2f}" if t is not None else f"{s.name}=ERR"
                    for s, (t, _, _) in zip(sensors, results)), flush=True)
            else:
                lines = [f"\033[H\033[J{ts}   interval {args.interval}s   "
                         f"{'CSV: ' + f.name if f else 'no CSV'}",
                         f"{'CH':<5}{'CS':>6}  {'Temp °C':>9}  {'R Ω':>9}  Status"]
                for s, (t, r, err) in zip(sensors, results):
                    if t is None:
                        lines.append(f"{s.name:<5}{'GPIO' + str(s.cs):>6}  {'---':>9}  {'---':>9}  {err}")
                    else:
                        lines.append(f"{s.name:<5}{'GPIO' + str(s.cs):>6}  {t:9.2f}  {r:9.2f}  OK")
                print("\n".join(lines), flush=True)

            next_t += args.interval
            time.sleep(max(0.0, next_t - time.monotonic()))
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        bus.close()


if __name__ == "__main__":
    sys.exit(main())
