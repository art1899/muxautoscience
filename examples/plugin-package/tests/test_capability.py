"""The capability follows labmux's conventions and combines with the standard library."""

from __future__ import annotations

from labmux.capabilities import STANDARD
from labmux.lint import lint_capability

from acme_labmux.capability import AcmeUvExposure


def test_follows_the_conventions() -> None:
    assert lint_capability(AcmeUvExposure, library=STANDARD) == []
