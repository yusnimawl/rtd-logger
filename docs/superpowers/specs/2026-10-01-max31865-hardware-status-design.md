# MAX31865 hardware status design

## Goal

Show, per configured channel, whether the MAX31865 is responding over SPI separately from whether an RTD is connected or producing a plausible PT100 reading. This is especially useful while the boards are installed but probes are not yet attached.

## Ownership and data flow

The acquisition service remains the only process that accesses SPI/GPIO. During each one-second acquisition cycle it performs a read-only MAX31865 configuration-register check for each channel and records the result with that cycle. The check compares the register value with the channel's configured mode while masking the self-clearing fault-clear bit. It does not change the board configuration or interfere with automatic conversion. A matching configuration readback means the IC is communicating as configured. A returned but mismatched value is reported as `CHECK FAILED` because it may indicate a wiring or configuration issue; it is not described as proof that the IC itself is dead. An SPI exception is reported as `BUS ERROR`.

Persist the IC check beside the channel reading in SQLite so the web page never accesses hardware. Add a migration-safe status field to channel readings (or an equivalent per-cycle record) and include status in the latest-channel query. Preserve existing rows as `unknown` until a new check is saved. The check timestamp is the channel's existing per-reading timestamp.

## Hardware page

Add a Hardware tab with one row per channel and a one-second refresh. Show IC status (`IC OK`, `CHECK FAILED`, `BUS ERROR`, or `UNKNOWN`), check time, RTD input status, measured resistance when available, and the raw driver fault message. A working IC with no probe must remain visibly `IC OK`; do not label it as a failed board merely because RTD data is missing or invalid.

For this PT100, room-to-50 °C use case, classify resistance outside a broad 90–130 Ω advisory band as `outside expected PT100 range—probe absent, wiring, or module configuration may need checking`. In-range resistance is only electrically plausible; it does not establish correct probe wiring, calibration, or temperature accuracy. Explicit MAX31865 fault messages remain visible. Never present the advisory classification as a certified sensor result.

## Failure handling and testing

An IC readback mismatch or bus exception is stored as a status for that channel and cycle without stopping the other channels. A failure to save status is handled through the existing storage-health path; the web page must not invent a successful status when storage is stale. Tests use a fake bus or mocked sensor and SQLite, never real GPIO. Cover matching/mismatching config readback, SPI exceptions, readings with no RTD, database migration from the current schema, and the Hardware page's status classification.

## Scope

The feature reports live register communication and RTD-input clues. It does not run an electrical continuity test, confirm every cable/terminal connection, validate the 3-wire jumper placement, or establish temperature accuracy. No additional web-to-SPI path is introduced.
