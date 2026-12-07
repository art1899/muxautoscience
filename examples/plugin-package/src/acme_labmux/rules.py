"""Safety rule ``acme.uv_exposure_limit``: a site's own ceiling on UV exposures.

A safety rule is one more check in the pipeline every request passes
(:mod:`labmux.safety.rules`).  Custom rules run after the built-in ones that
can refuse (emergency stop, deny list, rate limit, interlocks, repeats) and
before the rule that decides on approval by risk.  A rule can only make the
lab stricter: it may refuse a request (``DENY``) or ask for a person's
approval (``CONFIRM``).  An ``ALLOW`` from a rule is a note for the audit
log, nothing more - the rules after it still have their say, so no plugin
can wave a request through.

This rule applies to every device of the ``acme_uv_exposure`` capability,
whichever driver it has: exposures longer than ``confirm_above_s`` need a
person's approval, exposures longer than ``refuse_above_s`` are refused.
A lab enables it in its configuration::

    safety:
      rules:
        - use: acme.uv_exposure_limit
          options: {confirm_above_s: 300, refuse_above_s: 1200}
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from labmux.errors import ConfigurationError, SafetyViolationError
from labmux.safety.rules import CommandRequest, Decision, SafetyRule, Verdict

if TYPE_CHECKING:
    from labmux.lab import Lab

__all__ = ["UvExposureLimit"]


class UvExposureLimit(SafetyRule):
    """Approval above one exposure time, refusal above another.

    :param confirm_above_s: exposures longer than this need a person's approval,
        whatever their risk level and whatever standing approvals say.
    :param refuse_above_s: exposures longer than this are refused.
    """

    name = "acme.uv_exposure_limit"
    # The verdict depends on the request alone, not on what a device reads right now.
    state_dependent = False

    def __init__(self, *, confirm_above_s: float | None = None, refuse_above_s: float | None = None) -> None:
        if confirm_above_s is None and refuse_above_s is None:
            raise ConfigurationError(
                "safety rule 'acme.uv_exposure_limit' needs confirm_above_s, refuse_above_s or both",
                hint="For example options: {confirm_above_s: 300, refuse_above_s: 1200}.",
            )
        for value in (confirm_above_s, refuse_above_s):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ConfigurationError(
                    f"safety rule 'acme.uv_exposure_limit': {value!r} is not a number of seconds"
                )
        self.confirm_above_s = confirm_above_s
        self.refuse_above_s = refuse_above_s

    async def evaluate(self, request: CommandRequest, lab: Lab) -> Decision | None:
        # Read the request; never change it.  Return None for requests this rule has no view on.
        if request.spec.capability != "acme_uv_exposure" or request.spec.name != "expose_uv":
            return None
        duration_s = float(request.params["duration_s"])
        if self.refuse_above_s is not None and duration_s > self.refuse_above_s:
            return Decision(
                Verdict.DENY,
                rules=(self.name,),
                error=SafetyViolationError(
                    f"{request.label}: exposures longer than {self.refuse_above_s:g} s are not allowed "
                    f"in this lab (asked for {duration_s:g} s)",
                    hint="Split the exposure into shorter ones, or ask the operator whether the "
                    "lab's limit should change.",
                ),
            )
        if self.confirm_above_s is not None and duration_s > self.confirm_above_s:
            return Decision(
                Verdict.CONFIRM,
                rules=(self.name,),
                reasons=(
                    f"exposure of {duration_s:g} s is longer than this lab's {self.confirm_above_s:g} s",
                ),
            )
        return None
