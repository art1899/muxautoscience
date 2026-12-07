"""acme-labmux: an example third-party package that extends labmux.

It adds one plugin to each of labmux's six plugin groups, registered through
entry points in ``pyproject.toml``:

==================  ===========================  ==========================================
group               name                         object
==================  ===========================  ==========================================
capabilities        ``acme_uv_exposure``         :class:`acme_labmux.capability.AcmeUvExposure`
simulators          ``acme_uv_exposure``         :class:`acme_labmux.sim.SimAcmeUvExposure`
drivers             ``acme.uv_chamber``          :class:`acme_labmux.driver.AcmeUvChamber`
safety_rules        ``acme.uv_exposure_limit``   :class:`acme_labmux.rules.UvExposureLimit`
transports          ``acme.pipe``                :class:`acme_labmux.transport.PipeTransport`
backends            ``acme.status``              :class:`acme_labmux.backend.StatusBackend`
==================  ===========================  ==========================================

The instrument, the ACME UVC-1, is made up; nothing here has touched hardware.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
