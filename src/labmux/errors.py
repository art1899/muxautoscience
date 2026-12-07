"""The labmux error taxonomy.

Every failure that can reach a caller - a Python script, an MCP client, or a
language model - is a :class:`LabmuxError` with a stable machine-readable
``code``, a human-readable ``message`` and, where one exists, a ``hint`` that
says what to do next.  Models recover far better from ``limit: maximum is 95``
than from a stack trace, so drivers should raise these rather than bare
exceptions.

The codes are part of the public interface (see ``docs/specification.md``,
section "Errors"): add new ones freely, but never repurpose an existing one.
"""

from __future__ import annotations

from typing import Any, ClassVar

__all__ = [
    "ApprovalAlreadyDecidedError",
    "ApprovalDeniedError",
    "ApprovalTimeoutError",
    "ApprovalUnavailableError",
    "AuditError",
    "CommandStoppedError",
    "CommandTimeoutError",
    "CommunicationError",
    "ConfigurationError",
    "DeviceBusyError",
    "DeviceError",
    "DeviceNotConnectedError",
    "DriverError",
    "EmergencyStopActiveError",
    "IdentityMismatchError",
    "InterlockError",
    "InvalidParametersError",
    "JobNotFoundError",
    "LabmuxError",
    "NotCancellableError",
    "NotSupportedError",
    "OutcomeUnknownError",
    "ProtocolValidationError",
    "RateLimitedError",
    "SafetyViolationError",
    "ShuttingDownError",
    "UnknownCommandError",
    "UnknownDeviceError",
    "UnknownPropertyError",
    "error_to_dict",
]


class LabmuxError(Exception):
    """Base class for every error labmux raises on purpose."""

    #: Stable identifier, safe to branch on.
    code: ClassVar[str] = "error"
    #: ``True`` when repeating the same request later may succeed unchanged.
    retryable: ClassVar[bool] = False

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        """Serialise to the wire form used in tool results and the audit log."""
        out: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out

    def __str__(self) -> str:
        return f"{self.message} ({self.hint})" if self.hint else self.message


# -- addressing ------------------------------------------------------------


class UnknownDeviceError(LabmuxError):
    """No device with that id is configured in this lab."""

    code = "unknown_device"


class UnknownCommandError(LabmuxError):
    """The device has no command with that name."""

    code = "unknown_command"


class UnknownPropertyError(LabmuxError):
    """The device has no property with that name."""

    code = "unknown_property"


class JobNotFoundError(LabmuxError):
    """No job with that id exists (it may have been evicted from history)."""

    code = "unknown_job"


class NotSupportedError(LabmuxError):
    """The capability defines this operation but this device does not implement it."""

    code = "not_supported"


# -- validation and safety ---------------------------------------------------


class InvalidParametersError(LabmuxError):
    """Parameters do not satisfy the command's schema or the device's limits.

    ``details["violations"]`` lists every problem as
    ``{"param": ..., "rule": ..., "message": ...}`` so a caller can fix all of
    them in one go.
    """

    code = "invalid_parameters"


class SafetyViolationError(LabmuxError):
    """A safety rule forbids this request (deny list, rate limit, policy)."""

    code = "safety_violation"


class RateLimitedError(SafetyViolationError):
    """Too many action commands in a short time; a brake on runaway loops."""

    code = "rate_limited"
    retryable = True


class InterlockError(LabmuxError):
    """A precondition for doing this safely is not met (for example a lid is open)."""

    code = "interlock"


class EmergencyStopActiveError(LabmuxError):
    """The lab is latched in emergency stop; only a human operator can reset it."""

    code = "emergency_stop_active"


class ApprovalDeniedError(LabmuxError):
    """A human reviewed the request and said no."""

    code = "approval_denied"


class ApprovalAlreadyDecidedError(LabmuxError):
    """An approval request was answered a second time, differently.

    The first answer stands.  ``details["first"]`` says what it was and who
    gave it (``approved``, ``approver``, ``channel``).
    """

    code = "approval_already_decided"


class ApprovalTimeoutError(LabmuxError):
    """Nobody answered the approval request in time; the request was not carried out."""

    code = "approval_timeout"


class ApprovalUnavailableError(LabmuxError):
    """The request needs human approval but no approval channel is attached."""

    code = "approval_unavailable"


class ProtocolValidationError(LabmuxError):
    """One or more steps of a protocol are invalid; nothing was executed.

    ``details["steps"]`` lists the failing steps with their individual errors.
    """

    code = "invalid_protocol"


# -- execution ---------------------------------------------------------------


class DeviceBusyError(LabmuxError):
    """The device is executing another action."""

    code = "device_busy"
    retryable = True


class NotCancellableError(LabmuxError):
    """The job is running a command that cannot be interrupted."""

    code = "not_cancellable"


class CommandStoppedError(LabmuxError):
    """A running command ended early because what it was waiting for was stopped.

    Raised by a driver whose long-running command notices that its process
    was ended from elsewhere: by the capability's stop command, by
    ``Device.stop()``, by the stop key on the instrument.  Such a command must
    never return a result - the shake did not last its ten minutes - and it
    did not fail either: say what was stopped and how far it had got.  Under a
    lab the job ends as *cancelled* with this message as its reason, and the
    device is not stopped again (the stop is what happened).
    """

    code = "stopped"


class ShuttingDownError(LabmuxError):
    """The lab is closing: it takes no new requests.

    Stop commands, ``stop_device`` and ``emergency_stop`` remain possible until
    the devices are disconnected.
    """

    code = "shutting_down"


class DeviceNotConnectedError(LabmuxError):
    """The device is configured but not connected."""

    code = "device_not_connected"
    retryable = True


class IdentityMismatchError(LabmuxError):
    """The instrument that answered is not the one the configuration expects.

    Raised at connect time when the identity an instrument reports (serial
    number, model) differs from the lab configuration's ``identity`` section.
    Typical causes: a re-plugged USB adapter that came back under another
    port name, or two identical instruments swapped on the bench.
    """

    code = "identity_mismatch"


class DeviceError(LabmuxError):
    """The instrument itself reported a fault.

    ``details["device_code"]`` carries the instrument's own error code when it
    has one.
    """

    code = "device_error"

    def __init__(
        self,
        message: str,
        *,
        device_code: str | int | None = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if device_code is not None:
            merged["device_code"] = device_code
        super().__init__(message, hint=hint, details=merged)
        self.device_code = device_code


class DriverError(LabmuxError):
    """A driver broke its contract, for example by returning a malformed result.

    The request was fine and the instrument may well have acted: this is a bug
    for the driver's author, not something the caller can fix by retrying.
    """

    code = "driver_error"


class CommunicationError(LabmuxError):
    """Talking to the instrument failed at the transport level."""

    code = "communication_error"
    retryable = True


class CommandTimeoutError(CommunicationError):
    """The instrument did not answer, or an operation did not finish, in time.

    Retryable as far as the line is concerned.  For a command that acts, the
    lab reports a time-out as not retryable, with a hint to read the
    instrument's state back first: the request may have reached the
    instrument, and sending it again could act twice.
    """

    code = "timeout"


class OutcomeUnknownError(CommunicationError):
    """The request was sent, and whether the instrument carried it out is unknown.

    Raised by a driver that lost the answer to a command after it went out -
    a connection that broke under it, a call that timed out on the far side.
    Not retryable: repeating the request could act twice.  Read the
    instrument's state back before deciding anything.  Under a lab the device
    goes into the error state, as after any communication error, and stays out
    of service until an operator has checked it and reconnected it: the
    instrument may still be acting.
    """

    code = "outcome_unknown"
    retryable = False


# -- setup -------------------------------------------------------------------


class AuditError(LabmuxError):
    """The audit log could not be written, so the request was refused.

    Nothing may act on hardware without a record of who asked for it.
    """

    code = "audit_unavailable"


class ConfigurationError(LabmuxError):
    """The lab configuration, a driver definition or a plugin is invalid."""

    code = "configuration_error"


def error_to_dict(exc: BaseException) -> dict[str, Any]:
    """Serialise any exception to the wire form.

    Exceptions that are not :class:`LabmuxError` are reported as
    ``internal_error`` with their type name: the message of an arbitrary
    exception can contain anything, but hiding it entirely would make driver
    bugs impossible to diagnose from a chat window.
    """
    if isinstance(exc, LabmuxError):
        return exc.to_dict()
    return {
        "code": "internal_error",
        "message": f"{type(exc).__name__}: {exc}",
        "retryable": False,
        "hint": "This is a bug in a driver or in labmux, not a problem with the request.",
    }
