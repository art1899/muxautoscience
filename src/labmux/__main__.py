"""``python -m labmux``: the same as the ``labmux`` command (see :mod:`labmux.cli`)."""

from __future__ import annotations

__all__: list[str] = []

if __name__ == "__main__":
    from labmux.cli import main

    raise SystemExit(main())
