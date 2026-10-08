# MAX31865 wiring — Raspberry Pi 3

Matches the channel configuration in `max31865_logger.py`: 16 MAX31865 modules sharing SPI0, each with its own manually controlled chip select.

For boot-time database logging and web service installation, follow [the Raspberry Pi setup guide](docs/SETUP.md). See [calibration guidance](docs/CALIBRATION.md) and [backup/recovery instructions](docs/BACKUP-RECOVERY.md) for operation after wiring is complete.

**GPIO numbers are BCM numbers. Physical pin numbers refer to the Pi's 40-pin header. Power off before wiring.**

## Shared connections

Connect these five signals to every module:

```text
Raspberry Pi 3                     MAX31865 × 16
(physical header pin)             Connect to EACH module

Pin  1 — 3.3V  ────────────────── VIN *
Pin  6 — GND   ────────────────── GND
Pin 23 — GPIO11 / SCLK ────────── CLK / SCK
Pin 19 — GPIO10 / MOSI ────────── SDI / DIN
Pin 21 — GPIO9  / MISO ────────── SDO / DOUT

Separate GPIO per module ──────── CS (see table below)
```

\* The VIN connection assumes an Adafruit-style breakout accepting 3.3 V at VIN. Verify your exact module's supply requirements and the combined current requirement of all 16 boards before powering them from the Pi. Use 3.3 V GPIO logic; do not apply 5 V to Pi GPIO inputs.

MOSI connects to the module's **SDI**, and MISO connects to **SDO**. Keep SPI wiring short and provide a common ground.

## Individual chip selects

| Module | BCM GPIO in code | Physical Pi pin | Module connection |
|---|---:|---:|---|
| T01 | 4 | 7 | CS |
| T02 | 5 | 29 | CS |
| T03 | 6 | 31 | CS |
| T04 | 12 | 32 | CS |
| T05 | 13 | 33 | CS |
| T06 | 16 | 36 | CS |
| T07 | 17 | 11 | CS |
| T08 | 19 | 35 | CS |
| T09 | 20 | 38 | CS |
| T10 | 21 | 40 | CS |
| T11 | 22 | 15 | CS |
| T12 | 23 | 16 | CS |
| T13 | 24 | 18 | CS |
| T14 | 25 | 22 | CS |
| T15 | 26 | 37 | CS |
| T16 | 27 | 13 | CS |

Leave physical pins **24 (CE0)** and **26 (CE1)** disconnected from the modules. The logger controls CS manually. Do not connect module CS pins together. The module's RDY output is unused by this logger.

## RTD sensor connections

The logger defaults to:

- 3-wire RTD configuration
- PT100 sensor: `r0 = 100` ohms
- Reference resistor: `rref = 430` ohms

Verify the actual sensor and reference resistor on your board. These defaults do not fit every MAX31865 module.

For an Adafruit-style board with a 3-wire PT100:

```text
3-wire PT100                      MAX31865 terminals

Same-end wire A ───────────────── F+
Same-end wire B ───────────────── RTD+
Other-end wire  ───────────────── RTD-
                                   │
                                  F-
                         (F- and RTD- linked)
```

Identify the same-end pair using a multimeter: the resistance between those two wires is very low compared with the resistance through the RTD. Do not rely solely on wire colors.

Set the board's **3-wire solder jumpers** as well. Software configuration alone is insufficient. Terminal positions and jumper layouts vary between manufacturers; follow the instructions for your exact board before cutting traces or soldering. For Adafruit boards, use the linked RTD wiring guide below.

## First hardware check

1. With power off, connect only T01 and its RTD sensor.
2. Check supply, ground, SPI wiring, CS, and RTD jumpers.
3. Power on the Pi and enable SPI through `sudo raspi-config` if it is not already enabled.
4. Run:

   ```bash
   cd /home/pi/rtd_logger
   python3 max31865_logger.py --scan
   ```

5. Confirm T01 reports a plausible temperature. With only T01 connected, the other channels reporting `NOT FOUND` is expected.
6. Power off before adding further modules, then repeat the scan.

For live readings without writing a CSV:

```bash
python3 max31865_logger.py --no-csv
```

The scan checks communication and sensor readings; it does not establish measurement accuracy or calibration.

## Automated tests

The repository includes pytest tests for temperature conversion, raw-register decoding, fault handling, SPI chip-select cleanup, storage, calibration, and simulated acquisition. Run them from the project directory with `python3 -m pytest -q`. They use mocked or simulated hardware and never verify physical wiring; use the scan procedure above for hardware bring-up.

## References

- [Adafruit MAX31865 pinouts](https://learn.adafruit.com/adafruit-max31865-rtd-pt100-amplifier/pinouts)
- [Adafruit RTD wiring and jumper configuration](https://learn.adafruit.com/adafruit-max31865-rtd-pt100-amplifier/rtd-wiring-config)
- [Adafruit Raspberry Pi SPI wiring](https://learn.adafruit.com/adafruit-max31865-rtd-pt100-amplifier/python-circuitpython)
