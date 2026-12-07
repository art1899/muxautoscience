## What changes for a user

<!-- One or two sentences. -->

## How it was tested

<!-- Commands you ran. For drivers: emulator only, or on the instrument (model, firmware)? -->

## Checklist

- [ ] `ruff format`, `ruff check`, `mypy` and `pytest` pass
- [ ] Failure paths are tested (timeouts, refusals, malformed replies, cancellation)
- [ ] Nothing a model can call approves, resets the emergency stop, lowers a risk or widens a limit
- [ ] Drivers: `labmux check --driver <name>` is clean, `stop()` is implemented, maturity is honest
- [ ] `CHANGELOG.md` has a line under "Unreleased"
