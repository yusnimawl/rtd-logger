# Task 4 implementation report: calibration fitting, captures, and profiles

## Status

Implemented Task 4. The public `CalibrationPoint` fields and `fit_linear(points)` interface match the plan. Calibration is linear per channel, with separate fit and validation evidence. Captures freeze committed original readings before reference entry. Profile activation and reversion are audited, and profile changes only affect future cycles.

## Changed files

- `rtd_logger/calibration.py` adds frozen `CalibrationPoint`, `CalibrationFit`, and `CalibrationCapture` records, linear least-squares fitting, and corrected-value extrapolation reporting. The fitter enforces one channel per fit, at least three unique original temperatures, finite values, nonduplicate inputs, and a usable temperature span. Optional `fault` and `excluded` attributes on evidence objects are omitted from the fit.
- `rtd_logger/storage.py` migrates existing databases by adding nullable corrected temperature and profile fields plus an extrapolation flag. It creates separate tables for immutable capture snapshots, manually entered fit/validation references, immutable profile versions and per-channel coefficients, and activation events. It also adds `capture_latest`, `add_calibration_reference`, `create_calibration_profile`, `get_calibration_profile`, `activate_calibration_profile`, and `revert_calibration_profile`.
- `create_calibration_profile` accepts only saved calibration point IDs. It verifies each point's persisted role and requires fit and validation evidence to come from distinct captures and distinct underlying per-channel `readings.sample_id` values. Required profile metadata is explicit: reference `model`, `certificate`, and `uncertainty`; for each channel, `channel_identity`, `probe_identity`, `module_configuration`, and `wiring_configuration`. Unknown details can be recorded as `not recorded`. Each accepted fit point's residual is stored in immutable profile evidence. Reversion applies the same passing independent validation check as activation.
- `Database.save_cycle` reads the active profile for each channel inside the cycle transaction and stores corrected temperature, profile ID, and extrapolation flag alongside the original value. It rejects nonfinite original temperatures and resistance values. Faulted and uncalibrated values keep corrected temperature and profile ID null. Existing saved rows are not rewritten. Capture validation independently rejects nonfinite stored temperatures or resistance.
- `tests/test_calibration.py` covers fit metrics, invalid/duplicate/mixed-channel data, exclusion and fault handling, saved-evidence binding and role checks, disjoint validation captures and underlying samples (including two captures of the same sample), required metadata, persisted residuals, independent validation and activation/reversion rejection, evidence immutability, frozen-reference association, freshness/fault/nonfinite temperature/resistance rejection, active-experiment blocking, future-only correction, and extrapolation flags.

## Verification

Compilation:

```text
$ python -m compileall -q rtd_logger tests
# exit 0; no output
```

Manual fit, capture, evidence, and future-only correction check:

```text
fit metrics, duplicate rejection, capture/reference snapshot, immutable profile, validation independence, future-only correction: PASS
```

Manual activation, reversion, experiment block, extrapolation, and capture rejection check:

```text
compile, activation/reversion audit, experiment block, extrapolation flag, stale/fault capture rejection: PASS
```

Scoped review-fix checks:

```text
compile, captured-point binding/roles, disjoint validation, validation gate on revert, residual evidence, metadata, nonfinite rejection: PASS
```

Final scoped re-review checks:

```text
compile, same-sample validation isolation, fit residual evidence, nonfinite temperature/resistance save and capture rejection: PASS
```

Per the brief, pytest was not run and no packages were installed. Hardware was not accessed. No Git or commit operation was attempted.

## Data and behavior notes

Calibration capture snapshots and nearby original-reading windows live separately from measurement history. Reference entry uses the captured original value and capture timestamp; the nearby window is retained for operator drift/spread inspection and is not treated as proof of bath stability. Probe identity remains operator-entered channel metadata. Validation points, signed and absolute errors, pass results, and pass counts are stored separately from fit residual metrics. Activation requires at least one passing validation point per selected channel and is blocked while an experiment is active. Reversion restores the previous channel profile when one exists, or returns that channel to uncalibrated readings.

No corrected values are clipped. Values outside the fit range are stored with the computed correction and `calibration_extrapolated=1`. The independent test module is present but remains unexecuted in this environment; execute it in a pytest-enabled environment before deployment.
