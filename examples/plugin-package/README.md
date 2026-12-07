# acme-labmux: an example package that extends labmux

This directory is a complete Python package that adds one plugin to each of labmux's six plugin
groups. Nothing in labmux refers to it: installing it is what makes its plugins available.
[docs/extending.md](../../docs/extending.md) walks through it file by file.

| group | name | file |
|---|---|---|
| capabilities | `acme_uv_exposure` | `src/acme_labmux/capability.py` |
| simulators | `acme_uv_exposure` | `src/acme_labmux/sim.py` |
| drivers | `acme.uv_chamber` | `src/acme_labmux/driver.py` |
| safety_rules | `acme.uv_exposure_limit` | `src/acme_labmux/rules.py` |
| transports | `acme.pipe` | `src/acme_labmux/transport.py` |
| backends | `acme.status` | `src/acme_labmux/backend.py` |

The instrument, the ACME UVC-1 UV chamber, is made up. The driver is written against a short
"manual" (a table of seven commands) in its module docstring and has only ever run against the emulator in the
same file. It is an example of the shape of a driver, not a driver for any real product.

## Try it

From this directory, in the virtual environment where labmux is installed:

```bash
pip install -e '.[test]'
```

```bash
labmux plugins --group drivers
```

```bash
labmux check -c lab.yaml
```

```bash
pytest
```

`lab.yaml` builds a lab with one simulated UV chamber (the driver runs against its emulator)
and the safety rule switched on. `pytest` runs the conformance checks of the driver and of the
simulator, the safety rule, the transport over a real pipe and the backend contract check.

Remove it again with:

```bash
pip uninstall acme-labmux
```

## Licence

Apache-2.0, like labmux.
