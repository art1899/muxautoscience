"""Does the safety policy protect what it reads as protecting?

A policy is written by a person for the lab in front of them, and read later
by people who trust it.  The dangerous mistakes are the quiet ones: a deny
rule for ``hs1`` in a lab whose shaker is called ``hs_1`` forbids nothing, an
interlock on a misspelt device never fires, a standing approval without a
device and a command approves everything, a rule "for everything on the pump"
does not hold back the pump's stop commands (nothing does), and
``confirm_at: never`` on real instruments asks nobody about anything.

:func:`review_policy` looks at a policy next to the devices it is meant for
and says so.  What can only be a mistake comes back as *errors* - a lab built
from a configuration file is refused (:func:`labmux.config.build_lab`); what
may be meant, but must not go unnoticed, comes back as *warnings*, which the
lab keeps and shows in its status.  A lab put together in code runs the same
review when it starts and reports everything as warnings.
"""

from __future__ import annotations

import difflib
import fnmatch
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from labmux.model import CommandSpec, Maturity
from labmux.safety.policy import Match, SafetyPolicy
from labmux.safety.rules import driver_maturity

if TYPE_CHECKING:
    from labmux.device import Device

__all__ = ["PolicyFindings", "review_policy"]


@dataclass
class PolicyFindings:
    """What :func:`review_policy` found."""

    #: Entries that cannot do anything as written (they match nothing).
    errors: list[str] = field(default_factory=list)
    #: Entries that do less, or more, than they read as doing.
    warnings: list[str] = field(default_factory=list)


def _command_names(device: Device) -> set[str]:
    """Every command name a rule for this device may refer to.

    The commands it offers, its opt-in commands that are switched off, and -
    for the generic twin of a real driver - the device-specific commands the
    twin lacks, so that the same configuration validates in a simulation.
    """
    lacking: frozenset[str] = getattr(type(device), "twin_missing", frozenset())
    return set(device.commands) | set(device.disabled_commands) | set(lacking)


def _spec(device: Device, name: str) -> CommandSpec | None:
    return device.commands.get(name) or device.disabled_commands.get(name)


def _matches(pattern: Match, devices: Mapping[str, Device]) -> tuple[list[tuple[Device, str]], str]:
    """The ``(device, command name)`` pairs a pattern selects - or why it selects none."""
    selected = [device for device in devices.values() if fnmatch.fnmatchcase(device.id, pattern.device)]
    if not selected:
        close = difflib.get_close_matches(pattern.device, list(devices), n=1, cutoff=0.5)
        nearest = (
            f"; did you mean {close[0]!r}?"
            if close
            else f" (devices: {', '.join(sorted(devices)) or 'none'})"
        )
        return [], f"no device matches {pattern.device!r}{nearest}"
    pairs = [
        (device, name)
        for device in selected
        for name in sorted(_command_names(device))
        if fnmatch.fnmatchcase(name, pattern.command)
    ]
    if pairs:
        return pairs, ""
    known = sorted({name for device in selected for name in _command_names(device)})
    close = difflib.get_close_matches(pattern.command, known, n=1, cutoff=0.5)
    whose = (
        selected[0].id if len(selected) == 1 else f"the {len(selected)} devices matching {pattern.device!r}"
    )
    nearest = f"; did you mean {close[0]!r}?" if close else ""
    return [], f"no command of {whose} matches {pattern.command!r}{nearest}"


def _sentence(text: str) -> str:
    """``text`` as a sentence: a full stop at the end, unless it is a question."""
    return text if text.endswith(("?", ".")) else text + "."


def _any_name(pattern: str) -> bool:
    """Whether ``pattern`` is ``*`` in another spelling (``**``, ``?*``): wildcards and nothing else."""
    return "*" in pattern and set(pattern) <= {"*", "?"}


def _stop_commands(pairs: list[tuple[Device, str]]) -> list[str]:
    return [
        f"{device.id}.{name}"
        for device, name in pairs
        if (spec := _spec(device, name)) is not None and spec.stop
    ]


def _unknown_params(bounds: Mapping[str, object], pairs: list[tuple[Device, str]]) -> str:
    """Why a standing approval's ``params`` match no command it selects; ``""`` if they can.

    A standing approval applies only while every parameter it lists is given,
    so a name that none of its commands has - a typo - makes it approve
    nothing.  Commands that this lab cannot inspect (a twin's missing ones)
    are given the benefit of the doubt.
    """
    specs = [spec for device, name in pairs if (spec := _spec(device, name)) is not None]
    if not specs or len(specs) < len(pairs):
        return ""
    known = sorted({name for spec in specs for name in spec.params.get("properties", {})})
    for name in bounds:
        if name in known:
            continue
        close = difflib.get_close_matches(name, known, n=1, cutoff=0.5)
        nearest = f"; did you mean {close[0]!r}?" if close else f" (parameters: {', '.join(known) or 'none'})"
        return f"its params name {name!r}, which no command it selects has{nearest}"
    return ""


def review_policy(policy: SafetyPolicy, devices: Mapping[str, Device]) -> PolicyFindings:
    """Check ``policy`` against the devices of the lab it is for."""
    found = PolicyFindings()

    def holds_back(where: str, pattern: Match, effect: str) -> None:
        """A rule that refuses things: it must match something, and it never refuses a stop."""
        pairs, problem = _matches(pattern, devices)
        if problem:
            found.errors.append(f"{where} ({pattern}): {_sentence(problem)} As written it {effect} nothing.")
            return
        stops = _stop_commands(pairs)
        if stops:
            only = " It matches nothing else, so it has no effect." if len(stops) == len(pairs) else ""
            found.warnings.append(
                f"{where} ({pattern}) does not hold back stop commands: {', '.join(stops)}. Nothing "
                f"does - a stop command always runs.{only}"
            )

    for index, deny in enumerate(policy.deny):
        holds_back(f"safety.deny[{index}]", deny, "forbids")
    for index, interlock in enumerate(policy.interlocks):
        holds_back(f"safety.interlocks[{index}].when", interlock.when, "guards")

    for index, allow in enumerate(policy.allow):
        where = f"safety.allow[{index}]"
        pairs, problem = _matches(allow, devices)
        if problem:
            found.errors.append(f"{where} ({allow}): {_sentence(problem)} As written it approves nothing.")
            continue
        unknown = _unknown_params(allow.params, pairs)
        if unknown:
            found.errors.append(f"{where} ({allow}): {_sentence(unknown)} As written it approves nothing.")
            continue
        if not (_any_name(allow.device) or _any_name(allow.command)):
            continue
        # A catch-all: say how much it covers.  (What it can never cover is left
        # out: stop commands and readings need no approval, commands marked
        # always_confirm and those above its max_risk still get one.)
        covered = [
            (device, name)
            for device, name in pairs
            if (spec := _spec(device, name)) is not None
            and not (spec.stop or spec.read_only or spec.always_confirm)
            and spec.risk <= allow.max_risk
        ]
        experimental = sorted(
            {
                f"{device.driver_name} ({device.id})"
                for device, _ in covered
                if driver_maturity(device) is Maturity.EXPERIMENTAL
            }
        )
        unproven = (
            f", including those of drivers that are still experimental: {', '.join(experimental)}"
            if experimental
            else ""
        )
        found.warnings.append(
            f"{where} ({allow}) is a catch-all: it approves in advance {len(covered)} command(s) on "
            f"{len({device.id for device, _ in covered})} device(s), up to {allow.max_risk.label} "
            f"risk{unproven}. Name the devices and commands it is meant for."
        )

    if policy.confirm_at is None:
        real = sorted(device.id for device in devices.values() if not device.simulated)
        if real:
            found.warnings.append(
                "safety.confirm_at is 'never': no request is put to a person, whatever its risk, "
                f"although this lab has real devices ({', '.join(real)}). That setting is meant for "
                "a lab in which everything is simulated."
            )
    return found
