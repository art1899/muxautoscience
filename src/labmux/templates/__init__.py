"""Files that ``labmux`` writes for its users, shipped as package data.

``demo_lab.yaml`` is the lab configuration ``labmux init`` writes: a bench of
simulated instruments on which a first-time user can try everything without
hardware, commented for someone who has never seen a lab configuration.  It
lives here, inside the package, so that an installed labmux can find it with
:mod:`importlib.resources`; ``examples/demo_lab.yaml`` in the repository is a
byte-identical copy for people browsing the source (a test keeps the two
equal).  There is no code in this package.
"""

from __future__ import annotations

__all__: list[str] = []
