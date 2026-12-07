"""labmux - one standard, safety-first interface between laboratory hardware and AI models.

The names most code needs are importable from here::

    from labmux import Lab, Device, Capability, command, prop, Q, Risk

* writing a driver: :class:`Device`, capability classes from
  :mod:`labmux.capabilities`, :func:`command`, :func:`prop`, :class:`Q`, :class:`Risk`;
* running a lab from Python: :class:`Lab`, :class:`CallContext`;
* giving a lab to a model: :class:`Toolset` (and the front ends
  :mod:`labmux.mcp_server` and :mod:`labmux.chat`).

Public API - stable within a major version - are the names in ``__all__`` of
these modules: :mod:`labmux.errors`, :mod:`labmux.model`,
:mod:`labmux.capability`, :mod:`labmux.device`, :mod:`labmux.capabilities`,
:mod:`labmux.transports`, :mod:`labmux.safety`, :mod:`labmux.registry`,
:mod:`labmux.lint`, :mod:`labmux.testing`, :mod:`labmux.lab`,
:mod:`labmux.tools`, :mod:`labmux.config`, :mod:`labmux.jobs`,
:mod:`labmux.context`, :mod:`labmux.sim` (simulators and twins),
:mod:`labmux.declarative` (YAML drivers), :mod:`labmux.agent` and
:mod:`labmux.agent.testing` (model back ends) and :mod:`labmux.mcp_server`;
of the other front ends, the entry points :func:`labmux.chat.run_chat`,
:func:`labmux.web.create_app` and :func:`labmux.web.run_console`.  Until 1.0
a minor version may change them (see ``docs/specification.md``).  A name with
a leading underscore - a module (``labmux._builtins``) or anything in one
(``labmux.registry._import``, ``labmux.device._RESERVED``) - is not public,
whatever module it is in, and may change in any release.
"""

from labmux.capability import Capability, Q, command, param_type, prop, result_type
from labmux.context import CallContext
from labmux.device import Device, NoOptions
from labmux.errors import LabmuxError
from labmux.jobs import Job, JobState, report_progress, run_for
from labmux.lab import Lab
from labmux.model import (
    SPEC_VERSION,
    AtLeastOneOf,
    AtMostOneOf,
    DeviceState,
    Escalation,
    ExactlyOneOf,
    Maturity,
    Risk,
)
from labmux.safety.policy import SafetyPolicy
from labmux.tools import Toolset

__version__ = "0.1.0"

__all__ = [
    "SPEC_VERSION",
    "AtLeastOneOf",
    "AtMostOneOf",
    "CallContext",
    "Capability",
    "Device",
    "DeviceState",
    "Escalation",
    "ExactlyOneOf",
    "Job",
    "JobState",
    "Lab",
    "LabmuxError",
    "Maturity",
    "NoOptions",
    "Q",
    "Risk",
    "SafetyPolicy",
    "Toolset",
    "__version__",
    "command",
    "param_type",
    "prop",
    "report_progress",
    "result_type",
    "run_for",
]
