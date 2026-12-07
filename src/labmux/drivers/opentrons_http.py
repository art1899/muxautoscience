"""A bridge to Opentrons OT-2 and Flex robots through their HTTP API (robot-server).

An Opentrons robot runs a web server on port 31950 that the Opentrons App uses.
This module offers three drivers that share one robot - in a lab
configuration they share one ``http`` transport defined under
``transports:`` - and an emulator of the part of that API they use:

* :class:`OpentronsRobot` (``opentrons.robot``) runs *protocols stored on the
  robot* through the standard ``program_run`` capability, homes the gantry,
  switches the rail lights and uploads protocol files from a directory the
  operator chose;
* :class:`OpentronsTemperatureModule` (``opentrons.temperature_module``) and
  :class:`OpentronsHeaterShaker` (``opentrons.heater_shaker``) drive the
  modules through the robot's *stateless command* endpoint, which works
  without a run.

A bridge hands a model's requests to a machine labmux did not program, so
every decision below leans towards refusing:

* **The operator decides what a model can reach.**  A protocol is offered
  only if its file name is listed in the option ``programs`` *and* the
  robot's latest analysis of it is ``ok``.  Protocols someone else stored on
  the robot never appear by themselves.  Protocol code reaches the robot only
  through ``upload_protocol``, which reads a file from the directory named in
  ``protocols_dir`` (no path components, no symbolic links): labmux never
  sends text a caller wrote.  Run-time parameters are checked against the
  robot's own analysis, and a run with non-default values is analysed again
  and refused unless that analysis is ``ok`` too.
* **Nothing is reported as done unless the robot said so.**  A command the
  robot accepted but could not carry out comes back as HTTP 201 with
  ``status: failed``; that is an error here.  ``waitUntilComplete`` is given a
  one-second limit (the API counts in milliseconds) and the command is then
  polled - never posted again.  A request that got no answer has an unknown
  outcome: the error says so and names the property to read.  ``stop()``
  returns only when the run is in a terminal state; otherwise it raises.  A
  run is never left going with nobody following it: when the play goes
  unanswered or the run is lost from sight, ``start_program`` asks the robot
  to stop it (the lab calls ``stop()`` only for cancelled or timed-out jobs)
  and says whether the robot confirmed.
* **Honest stop.**  A run is stopped with the robot's ``stop`` action, which
  is asynchronous: the driver waits (``stop_wait_s``) for ``stopped``.  A
  homing move cannot be halted through the API at all; ``stop()`` says so
  instead of returning.  Neither is a safety function: the E-stop button
  (Flex) and the power switch are.
* **Everything that comes back is hostile.**  Names, metadata, error texts
  and statuses are stripped of control characters and bounded before they
  reach a result, an error or a description; identifiers are checked against
  a strict pattern before they are put into a URL.
* **No TLS, no authentication.**  An OT-2, and a Flex without Opentrons'
  access control, accept commands from anyone on their network: keep the
  robot on an isolated network.  Flex access control ("Compliance Ready
  Software") is not supported; a robot that demands credentials (HTTP 401,
  403 or 451) is refused with an error that says so.

:class:`OpentronsEmulator` models protocols, analyses, runs and their status
machine (a failing run, a run that stops for an open door, a stop that takes
a moment), the stateless commands of the two modules, lights, homing and
``/health`` for both robot models.  It is written from the research notes on
robot-server, not from this driver: it does not use the driver's request
code, so that a mistake there cannot cancel itself out.

Verified against: that emulator only, through
:class:`~labmux.transports.http.EmulatedHttpTransport`.  Facts about the API
come from reading robot-server's sources (Flex software 10.1.0, OT-2 software
26.6.0) and from a stub server checked with the ``opentrons`` 10.1.0 package's
own models.  Never run against a robot or a real robot-server; see
``docs/drivers/opentrons.md`` for what a person must check first.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import datetime
import email.parser
import email.policy
import itertools
import json
import math
import os
import re
import secrets
import stat
import time
import unicodedata
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing_extensions import TypedDict

from labmux.capabilities.program_run import ProgramInfo, ProgramResult, ProgramRun, Sample
from labmux.capabilities.shaking import Shaking
from labmux.capabilities.temperature import TemperatureControl
from labmux.capability import Q, command, prop, result_type
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
    IdentityMismatchError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
    OutcomeUnknownError,
)
from labmux.jobs import report_progress, run_for
from labmux.model import Maturity, Risk
from labmux.transports.base import BaseTransport
from labmux.transports.http import BaseHttpTransport, EmulatedHttpTransport, HttpRequest, HttpResponse

__all__ = [
    "ModuleOptions",
    "OpentronsEmulator",
    "OpentronsHeaterShaker",
    "OpentronsRobot",
    "OpentronsTemperatureModule",
    "PipetteInfo",
    "RobotOptions",
    "RunControl",
    "UploadResult",
]

#: HTTP API version sent in ``Opentrons-Version`` on every request.  Robot-server
#: serves 2 to 4 (robot software 6.3 and newer serve 4); nothing this driver uses
#: changed between 3 and 4.
API_VERSION = "4"
_HEADERS = {"Opentrons-Version": API_VERSION}
_MODELS = {"OT-2 Standard": "OT-2", "OT-3 Standard": "Flex"}
#: Server-side wait for ``waitUntilComplete``, in milliseconds as the API counts.
_WAIT_MS = 1000

#: Statuses with which nginx, in front of robot-server on the robot, answers for a server that failed
#: or did not answer in time: a request that got one may have been carried out.
_GATEWAY = frozenset({502, 504})

_TERMINAL = frozenset({"stopped", "failed", "succeeded"})
#: How many of a protocol's newest analyses are searched for the one made with its default values.
_ANALYSES_SCANNED = 100
#: Run statuses that wait for a person at the robot; labmux never resumes them.
_NEEDS_PERSON = {
    "paused": "paused - waiting for someone to resume it (resume_run, or the robot's touchscreen)",
    "blocked-by-open-door": "stopped by an open door - a person must close it, then resume the run",
    "awaiting-recovery": "waiting for error recovery - a person must decide at the robot",
    "awaiting-recovery-paused": "waiting for error recovery (paused) - a person must decide at the robot",
    "awaiting-recovery-blocked-by-open-door": "waiting for error recovery with the door open - a person "
    "must close it and decide at the robot",
}
_ESTOP_IDS = frozenset({"EstopNotAttached", "EstopEngaged", "EstopNotAcknowledged"})
#: 409 refusals that exist only with Flex access control (report sec. 1.9): not a busy robot.
_AUDIT_IDS = frozenset({"RunSignoffRequired", "NoCurrentAuditLogFound"})
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_FILE = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\.(py|json)$"
_FILE_RE = re.compile(_FILE)

_AUTH_HINT = (
    "This robot demands credentials: Opentrons access control (Flex 'Compliance Ready Software') is "
    "switched on, and this driver does not support it. labmux cannot log in; operate this robot from "
    "the Opentrons App, or ask its administrator."
)
_ESTOP_HINT = (
    "The robot's E-stop is pressed, missing or not acknowledged. A person must release it and "
    "acknowledge it on the touchscreen; then retry."
)
_RUN_ACTIVE_HINT = (
    "A protocol run is active on the robot (perhaps started at its touchscreen or in the Opentrons "
    "App). Wait for it to end, or stop it with the robot device's stop_program; then retry."
)
_STOP_HINT = (
    "A person must look at the robot now. To halt motion, press the E-stop button (Flex) or switch the "
    "robot off at its power switch (OT-2). Read run_status to see whether the stop completes."
)
_HOME_HINT = (
    "A homing move cannot be halted through the robot's API. If anything is in the way, press the "
    "E-stop button (Flex) or switch the robot off (OT-2); otherwise wait until it ends."
)
_UNKNOWN_HINT = (
    "Read {check} to find out what happened. labmux did not send the request again; do not repeat it "
    "before checking."
)


# -- hostile input ----------------------------------------------------------------


def _text(value: object, limit: int = 200) -> str:
    """Text from the robot made safe to show: no control or format characters, one line, bounded."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return ""
    raw = str(value)[: limit * 4]
    kept = "".join(" " if unicodedata.category(ch)[0] == "C" or ch in "\u2028\u2029" else ch for ch in raw)
    text = " ".join(kept.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _seq(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _id(value: object, what: str) -> str:
    """An identifier from the robot, checked before it goes into a URL."""
    if isinstance(value, str) and _ID.fullmatch(value):
        return value
    raise CommunicationError(
        f"the robot sent an unusable {what} ({_text(value, 40)!r})",
        hint="This does not look like an Opentrons robot-server this driver knows; check base_url and "
        "the robot's software version.",
    )


def _number(value: object, what: str, low: float = -100.0, high: float = 10_000.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise DeviceError(
            f"the robot did not report a usable {what} ({_text(value, 40)!r})",
            hint="The module may be disconnected or updating; check it in the Opentrons App.",
        )
    if not low <= value <= high:
        raise DeviceError(f"the robot reported an implausible {what}: {value}", hint="Check the module.")
    return float(value)


def _status(run: Mapping[str, Any]) -> str:
    return _text(run.get("status"), 48) or "unknown"


def _refusal(status: int, body: object, where: str) -> LabmuxError:
    """An error response of robot-server as a labmux error (both error envelopes)."""
    data = _obj(body)
    first = _obj((_seq(data.get("errors")) or [None])[0])
    error_id = _text(first.get("id"), 60)
    detail = _text(
        first.get("detail") or first.get("title") or data.get("message") or data.get("debugMessage"), 300
    )
    code = _text(first.get("errorCode") or data.get("errorCode"), 12)
    message = f"{where}: the robot answered HTTP {status}{f' {error_id}' if error_id else ''}"
    message += f": {detail}" if detail else ""
    details: dict[str, Any] = {
        "http_status": status,
        "error_id": error_id or None,
        "error_code": code or None,
    }
    if error_id in _ESTOP_IDS:
        return InterlockError(message, hint=_ESTOP_HINT, details=details)
    if (status in (401, 403, 451) and error_id != "NotSupportedOnOT2") or error_id in _AUDIT_IDS:
        return DeviceError(message, device_code=status, hint=_AUTH_HINT, details=details)
    if status == 409:
        busy = error_id in ("RunAlreadyActive", "RunActive", "ProtocolRunIsActive", "RunNotIdle")
        hint = _RUN_ACTIVE_HINT if busy else "The run is not in a state that allows this; read run_status."
        return InterlockError(message, hint=hint, details=details)
    if status == 404:
        hint = (
            "It no longer exists on the robot, which keeps a bounded history; read the device's state again."
        )
    elif status == 503:
        hint = "The robot is starting up or busy; wait a minute and retry."
    else:
        hint = (
            "The robot rejected the request. Its software may differ from the versions this driver was "
            "written for (see docs/drivers/opentrons.md)."
        )
    return DeviceError(message, device_code=code or status, hint=hint, details=details)


# -- protocol files ---------------------------------------------------------------


def _read_protocol(directory: str | os.PathLike[str], file_name: str, limit: int) -> bytes:
    """Read ``file_name`` from ``directory``: a plain file directly inside it, no links, bounded."""
    if not _FILE_RE.fullmatch(file_name):
        raise InvalidParametersError(
            f"{_text(file_name, 120)!r} is not a protocol file name",
            hint="Give the bare name of a .py or .json file in the protocols directory, e.g. 'pcr_setup.py'.",
        )
    root = os.path.realpath(directory)
    path = os.path.join(root, file_name)
    try:
        if os.path.islink(path) or os.path.realpath(path) != path:
            raise InvalidParametersError(
                f"{file_name!r} is a symbolic link; only plain files in the protocols directory are uploaded",
                hint="Ask an operator to copy the file into the protocols directory.",
            )
        # A FIFO or device would block open() or read(): refuse anything but a plain file first.
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise InvalidParametersError(
                f"{file_name!r} is not a plain file", hint="Ask an operator to check the protocols directory."
            )
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise InvalidParametersError(
                    f"{file_name!r} is not a plain file of at most {limit} bytes",
                    hint="Ask an operator to check the file in the protocols directory.",
                )
            return handle.read(limit + 1)[:limit]
    except FileNotFoundError:
        try:
            present = sorted(n for n in os.listdir(root) if _FILE_RE.fullmatch(n))[:20]
        except OSError:
            present = []
        raise InvalidParametersError(
            f"there is no protocol file {file_name!r} in the protocols directory",
            hint=f"Files there: {', '.join(present) or '(none)'}.",
        ) from None
    except OSError as exc:
        raise ConfigurationError(
            f"could not read protocol file {file_name!r}: {type(exc).__name__}",
            hint="Ask an operator to check that the protocols directory and the file are readable.",
        ) from None


def _multipart(file_name: str, content: bytes) -> tuple[bytes, str]:
    """The ``multipart/form-data`` body of ``POST /protocols``: one part named ``files``."""
    boundary = f"labmux-{secrets.token_hex(16)}"
    kind = "application/json" if file_name.endswith(".json") else "text/x-python"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{file_name}"\r\n'
        f"Content-Type: {kind}\r\n\r\n"
    )
    body = head.encode("ascii") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


def _main_file(protocol: Mapping[str, Any]) -> str | None:
    for item in _seq(protocol.get("files")):
        entry = _obj(item)
        if entry.get("role") == "main" and isinstance(entry.get("name"), str):
            return str(entry["name"])
    return None


def _parameter_text(spec: Mapping[str, Any]) -> str:
    """One run-time parameter definition from an analysis, in words."""
    name = _text(spec.get("variableName"), 60)
    kind = _text(spec.get("type"), 12)
    parts = [f"default {_text(spec.get('default'), 40)}"]
    if "min" in spec or "max" in spec:
        parts.append(f"{_text(spec.get('min'), 20)} to {_text(spec.get('max'), 20)}")
    choices = [_text(_obj(c).get("value"), 30) for c in _seq(spec.get("choices"))[:10]]
    if choices:
        parts.append("one of " + "/".join(choices))
    if spec.get("suffix"):
        parts.append(_text(spec.get("suffix"), 20))
    description = _text(spec.get("description"), 120)
    return f"{name} ({kind}, {', '.join(parts)})" + (f": {description}" if description else "")


def _analysis_lists(analysis: Mapping[str, Any]) -> tuple[list[str], list[str], list[str], int]:
    """Labware, pipettes, parameters and step count of an analysis, as bounded text."""
    labware = []
    for item in _seq(analysis.get("labware"))[:24]:
        entry = _obj(item)
        slot = _text(_obj(entry.get("location")).get("slotName"), 8)
        labware.append(_text(entry.get("loadName"), 60) + (f" in slot {slot}" if slot else ""))
    pipettes = [
        f"{_text(_obj(p).get('pipetteName'), 40)} on {_text(_obj(p).get('mount'), 10)}"
        for p in _seq(analysis.get("pipettes"))[:4]
    ]
    parameters = [_parameter_text(_obj(p)) for p in _seq(analysis.get("runTimeParameters"))[:16]]
    return labware, pipettes, parameters, len(_seq(analysis.get("commands")))


def _check_parameters(program: str, analysis: Mapping[str, Any], values: Mapping[str, Any]) -> None:
    """Refuse run-time parameter values the protocol's own definitions do not allow."""
    defs = {
        str(spec["variableName"]): spec
        for spec in map(_obj, _seq(analysis.get("runTimeParameters")))
        if isinstance(spec.get("variableName"), str)
    }
    for key, value in values.items():
        spec = defs.get(key)
        if spec is None:
            names = ", ".join(sorted(_text(n, 60) for n in defs)) or "(none)"
            raise InvalidParametersError(
                f"program {program!r} has no run-time parameter {_text(key, 60)!r}",
                hint=f"Its parameters: {names}. Read programs for their meaning.",
            )
        number = isinstance(value, int | float) and not isinstance(value, bool)
        choices = [_obj(c).get("value") for c in _seq(spec.get("choices"))]
        kind = spec.get("type")
        if choices:
            allowed = any(
                value == c and (type(value) is type(c) or (number and isinstance(c, int | float)))
                for c in choices
            )
        elif kind == "bool":
            allowed = isinstance(value, bool)
        elif kind in ("int", "float") and number:
            low, high = spec.get("min"), spec.get("max")
            allowed = (kind == "float" or isinstance(value, int)) and (
                isinstance(low, int | float) and isinstance(high, int | float) and low <= value <= high
            )
        else:  # csv_file and anything newer: not supported
            allowed = False
        if not allowed:
            raise InvalidParametersError(
                f"run-time parameter {_text(key, 60)!r} of program {program!r} does not accept "
                f"{_text(repr(value), 60)}",
                hint=f"Its definition: {_parameter_text(spec)}. File (CSV) parameters are not supported.",
            )


# -- options and result types -----------------------------------------------------


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    robot_model: Literal["OT-2", "Flex"] | None = Field(
        default=None,
        description="The robot this device must be (refused at connect otherwise); also the model emulated.",
    )
    poll_interval_s: float = Field(
        default=1.0, gt=0, le=60, description="How often a run or command is polled."
    )
    command_wait_s: float = Field(
        default=120.0, gt=0, le=3600, description="Longest wait for a module or homing command to finish."
    )
    stop_wait_s: float = Field(
        default=8.0,
        gt=0,
        le=120,
        description="Longest wait in stop() for the robot to confirm a stopped run. A stop never waits "
        "longer than 80 % of the lab's stop_timeout_s, whatever this says.",
    )
    time_scale: float = Field(
        default=1.0, gt=0, le=100_000, description="Simulation only: emulated speed-up."
    )


class RobotOptions(_Options):
    """Options of :class:`OpentronsRobot`."""

    programs: list[str] = Field(
        default_factory=list,
        description="Main file names of the protocols callers may run, e.g. ['pcr_setup.py'].",
    )
    protocols_dir: Path | None = Field(
        default=None,
        description="Directory whose files upload_protocol may send to the robot. In a lab configuration "
        "a relative path is taken relative to the configuration file.",
    )
    analysis_wait_s: float = Field(default=300.0, gt=0, le=3600, description="Longest wait for an analysis.")
    max_protocol_bytes: int = Field(default=1_048_576, gt=0, le=16_777_216)

    @field_validator("programs")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _FILE_RE.fullmatch(name):
                raise ValueError(
                    f"{name!r} is not a protocol file name (letters, digits, '_.-', ending .py/.json)"
                )
        if len(set(value)) != len(value):
            raise ValueError("a program is listed twice")
        return value

    @field_validator("protocols_dir")
    @classmethod
    def _directory(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        value = value.expanduser()
        if not value.is_absolute():
            # A lab configuration hands it over absolute (relative to the file); only code that builds
            # the driver itself can get here, and the process's working directory is no anchor.
            raise ValueError(
                f"protocols_dir {str(value)!r} is a relative path: give an absolute one when the driver "
                "is built in Python (in a lab configuration file, a relative path is taken relative to "
                "the file)"
            )
        if not value.is_dir():
            raise ValueError(f"protocols_dir {str(value)!r} is not a directory")
        return value


class ModuleOptions(_Options):
    """Options of the module drivers."""

    serial_number: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_.-]{1,64}$",
        description="Serial number of the module to drive; may be left out when exactly one of its kind is attached.",
    )


@result_type
class UploadResult(TypedDict):
    """What the robot made of an uploaded protocol file."""

    program_name: Annotated[str, Q(description="The file name; start_program runs it under this name.")]
    protocol_id: Annotated[str, Q(description="The robot's identifier for the stored protocol.")]
    analysis_result: Annotated[str, Q(description="'ok', 'not-ok' or 'parameter-value-required'.")]
    offered: Annotated[bool, Q(description="Whether programs offers it: listed by the lab and analysed ok.")]
    errors: Annotated[list[str], Q(description="The analysis errors, if any.")]
    labware: Annotated[list[str], Q(description="Labware the protocol loads, with its deck slot.")]
    pipettes: Annotated[list[str], Q(description="Pipettes the protocol uses, with their mount.")]
    parameters: Annotated[list[str], Q(description="Run-time parameters start_program accepts.")]
    step_count: Annotated[int, Q("1", description="Steps in the robot's simulated run of the protocol.")]


@result_type
class RunControl(TypedDict):
    """The state of the run after a pause or resume request."""

    run_id: Annotated[str, Q(description="The robot's identifier for the run.")]
    run_status: Annotated[str, Q(description="The run's status as the robot reported it last.")]
    confirmed: Annotated[bool, Q(description="Whether the robot has reached the requested state yet.")]


@result_type
class PipetteInfo(TypedDict):
    """A pipette attached to the robot."""

    mount: Annotated[str, Q(description="'left' or 'right'.")]
    name: Annotated[
        str | None, Q(description="Pipette name, e.g. p300_single_gen2; null for an empty mount.")
    ]
    model: Annotated[str | None, Q(description="Pipette model and revision; null for an empty mount.")]


# -- shared driver code -----------------------------------------------------------


class _OpentronsDevice(Device):
    """What the three Opentrons drivers share: requests, identity, stateless commands."""

    vendor = "Opentrons"
    maturity = Maturity.EXPERIMENTAL
    transport_kind = "http"
    Options: ClassVar[type[BaseModel]] = _Options

    def __init__(self, device_id: str, **kwargs: Any) -> None:
        super().__init__(device_id, **kwargs)
        self._robot: dict[str, Any] = {}

    @classmethod
    def simulator(cls, options: BaseModel) -> BaseTransport | None:
        """An :class:`OpentronsEmulator` of the configured robot model (Flex if none)."""
        model = getattr(options, "robot_model", None) or "Flex"
        emulator = OpentronsEmulator(model, time_scale=float(getattr(options, "time_scale", 1.0)))
        cls._prepare_emulator(emulator, options)
        return EmulatedHttpTransport(emulator)

    @classmethod
    def _prepare_emulator(cls, emulator: OpentronsEmulator, options: BaseModel) -> None:
        """Make the emulated robot match the configuration (modules, stored programs)."""

    # -- plumbing -------------------------------------------------------------

    @property
    def _http(self) -> BaseHttpTransport:
        if not isinstance(self.transport, BaseHttpTransport):
            raise DriverError(f"device {self.id!r} has no HTTP transport", hint="This is a driver bug.")
        return self.transport

    @property
    def _scale(self) -> float:
        # Only an emulated robot runs fast; a real one ignores the option.
        return float(getattr(self.options, "time_scale", 1.0)) if self.simulated else 1.0

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds / self._scale)

    def _deadline(self, seconds: float) -> float:
        return asyncio.get_running_loop().time() + seconds / self._scale

    def _passed(self, deadline: float) -> bool:
        return asyncio.get_running_loop().time() >= deadline

    async def _call(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """One request with the version header; a 2xx JSON object or a labmux error."""
        response = await self._http.request(
            method,
            path,
            json=json,
            params=params,
            content=content,
            headers={**_HEADERS, **(headers or {})},
            timeout_s=timeout_s,
            expect="any",
        )
        where = f"{method} {path}"
        if not response.ok:
            try:
                body: Any = response.json()
            except LabmuxError:
                body = None
            raise _refusal(response.status, body, where)
        body = response.json()
        if not isinstance(body, dict):
            raise CommunicationError(
                f"{where}: the robot's answer is not a JSON object",
                hint="Check base_url and the robot's software version against docs/drivers/opentrons.md.",
            )
        return body

    async def _post_once(self, path: str, *, what: str, check: str, **kwargs: Any) -> dict[str, Any]:
        """A POST that must not be repeated: no answer means an unknown outcome, and says so."""
        try:
            return await self._call("POST", path, **kwargs)
        except DeviceError as exc:
            if exc.details.get("http_status") not in _GATEWAY:
                raise
            # The robot's nginx answered for robot-server: the request may have reached it all the same.
            raise OutcomeUnknownError(
                f"{what}: {exc.message} (from the robot's web front end, not its API); the outcome is "
                "unknown - the robot may have carried it out",
                hint=_UNKNOWN_HINT.format(check=check),
                details={"outcome": "unknown", "http_status": exc.details.get("http_status")},
            ) from exc
        except CommunicationError as exc:  # time-outs included: the request may have reached the robot
            raise OutcomeUnknownError(
                f"{what}: {exc.message}; the outcome is unknown - the robot may have carried it out",
                hint=_UNKNOWN_HINT.format(check=check),
                details={"outcome": "unknown"},
            ) from exc

    async def _stateless(self, command_type: str, params: dict[str, Any], *, check: str, hint: str) -> None:
        """Run one command through ``POST /commands`` and wait (bounded) until the robot reports its end."""
        reply = await self._post_once(
            "/commands",
            json={"data": {"commandType": command_type, "params": params}},
            params={"waitUntilComplete": "true", "timeout": _WAIT_MS},
            what=command_type,
            check=check,
        )
        found = _obj(reply.get("data"))
        if found.get("commandType") != command_type:
            raise OutcomeUnknownError(
                f"{command_type}: the robot answered with another command; the outcome is unknown",
                hint=_UNKNOWN_HINT.format(check=check),
            )
        command_id = _id(found.get("id"), "command id")
        deadline = self._deadline(float(getattr(self.options, "command_wait_s", 120.0)))
        while found.get("status") in ("queued", "running"):
            if self._passed(deadline):
                raise OutcomeUnknownError(
                    f"{command_type} is still {found.get('status')} on the robot; the outcome is unknown",
                    hint=_UNKNOWN_HINT.format(check=check),
                    details={"outcome": "unknown", "command_id": command_id},
                )
            await self._sleep(float(getattr(self.options, "poll_interval_s", 1.0)))
            try:
                found = _obj((await self._call("GET", f"/commands/{command_id}")).get("data"))
            except CommunicationError as exc:
                # The command was accepted and may still be running: say so, never post it again.
                raise OutcomeUnknownError(
                    f"{command_type}: lost track of the command while it ran ({exc.message}); the outcome "
                    "is unknown",
                    hint=_UNKNOWN_HINT.format(check=check),
                    details={"outcome": "unknown", "command_id": command_id},
                ) from exc
        if found.get("status") == "succeeded":
            return
        error = _obj(found.get("error"))
        if found.get("status") == "failed":
            raise DeviceError(
                f"the robot could not carry out {command_type}: {_text(error.get('errorType'), 60)}: "
                f"{_text(error.get('detail'), 300)}",
                device_code=_text(error.get("errorCode"), 12) or None,
                hint=hint,
            )
        raise OutcomeUnknownError(
            f"{command_type} ended with an unknown status {_status(found)!r}; the outcome is unknown",
            hint=_UNKNOWN_HINT.format(check=check),
        )

    # -- lifecycle ------------------------------------------------------------

    async def on_connect(self) -> None:
        """Refuse anything that is not an Opentrons robot-server serving HTTP API version 4."""
        response = await self._http.request("GET", "/health", headers=_HEADERS, expect="any")
        if not response.ok:
            try:
                body: Any = response.json()
            except LabmuxError:
                body = None
            raise _refusal(response.status, body, "GET /health")
        served = response.headers.get("Opentrons-Version")
        health = _obj(response.json())
        model = _MODELS.get(str(health.get("robot_model")))
        if served is None or model is None:
            raise ConfigurationError(
                f"device {self.id!r}: the server at the configured address is not an Opentrons robot",
                hint="Check base_url: an Opentrons robot answers on port 31950, e.g. http://192.168.1.40:31950.",
            )
        if served.strip() != API_VERSION:
            raise ConfigurationError(
                f"device {self.id!r}: the robot serves HTTP API version {_text(served, 10)!r}; this driver "
                f"needs version {API_VERSION}",
                hint="Update the robot's software (robot software 6.3 or newer serves version 4).",
            )
        expected = getattr(self.options, "robot_model", None)
        if expected is not None and expected != model:
            raise IdentityMismatchError(
                f"device {self.id!r}: the robot is an {model}, but the configuration expects an {expected}",
                hint="Check base_url, or correct robot_model in the device's options.",
            )
        self._robot = {
            "robot_model": model,
            "robot_name": _text(health.get("name"), 64),
            "robot_serial": _text(health.get("robot_serial"), 64),
            "robot_software": _text(health.get("api_version"), 32),
            "robot_firmware": _text(health.get("fw_version"), 64),
        }

    @property
    def _flex(self) -> bool:
        return self._robot.get("robot_model") == "Flex"

    async def _current_run(self) -> tuple[str | None, dict[str, Any]]:
        """The robot's current run (any status) and its resource, or ``(None, {})``."""
        body = await self._call("GET", "/runs", params={"pageLength": 1})
        href = _obj(_obj(body.get("links")).get("current")).get("href")
        if href is None:
            return None, {}
        found = re.fullmatch(
            r"/runs/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})", href if isinstance(href, str) else ""
        )
        if found is None:
            raise CommunicationError(
                f"the robot named its current run {_text(href, 80)!r}, which this driver cannot use",
                hint="Check the robot's software version against docs/drivers/opentrons.md.",
            )
        return found[1], await self._get_run(found[1])

    async def _get_run(self, run_id: str) -> dict[str, Any]:
        return _obj((await self._call("GET", f"/runs/{run_id}")).get("data"))

    async def _require_no_run(self) -> None:
        run_id, run = await self._current_run()
        if run_id is not None and _status(run) not in _TERMINAL:
            raise InterlockError(f"run {run_id} is {_status(run)} on the robot", hint=_RUN_ACTIVE_HINT)


# -- the robot --------------------------------------------------------------------


class OpentronsRobot(_OpentronsDevice, ProgramRun):
    """An Opentrons OT-2 or Flex liquid-handling robot, running protocols stored on it (experimental).

    Runs only protocols the lab listed in its configuration whose analysis on the robot is ok. stop()
    and stop_program end a run with the robot's software stop and report it stopped only once the
    robot confirms; a homing move cannot be halted from software at all. Neither replaces the E-stop
    button (Flex) or the power switch.
    """

    driver = "opentrons.robot"
    model = "OT-2 / Flex"
    Options = RobotOptions
    unsupported_params = {"start_program": ["samples", "run_label"]}
    options: RobotOptions

    def __init__(self, device_id: str, **kwargs: Any) -> None:
        super().__init__(device_id, **kwargs)
        #: Stop requests so far (see ``_stop_current_run``).
        self._stops = 0

    @classmethod
    def _prepare_emulator(cls, emulator: OpentronsEmulator, options: BaseModel) -> None:
        # A dry run starts with the lab's programs already stored on the emulated robot.
        if isinstance(options, RobotOptions) and options.protocols_dir is not None:
            for name in options.programs:
                try:
                    content = _read_protocol(options.protocols_dir, name, options.max_protocol_bytes)
                except LabmuxError:
                    continue
                emulator.add_protocol(name, content)

    async def identify(self) -> dict[str, Any]:
        """``serial``, ``model``, ``name`` and software versions from ``GET /health``."""
        return {
            "serial": self._robot.get("robot_serial"),
            "model": self._robot.get("robot_model"),
            "name": self._robot.get("robot_name"),
            "software": self._robot.get("robot_software"),
            "firmware": self._robot.get("robot_firmware"),
        }

    # -- programs -------------------------------------------------------------

    async def _stored(self) -> dict[str, dict[str, Any]]:
        """The newest stored protocol for each allowed file name."""
        allowed = set(self.options.programs)
        if not allowed:
            return {}
        newest: dict[str, dict[str, Any]] = {}
        for protocol in map(_obj, _seq((await self._call("GET", "/protocols")).get("data"))):
            name = _main_file(protocol)
            if name in allowed and str(protocol.get("createdAt", "")) >= str(
                newest.get(name, {}).get("createdAt", "")
            ):
                newest[name] = protocol
        return newest

    async def _analysis(self, protocol_id: str, analysis_id: str) -> dict[str, Any]:
        path = f"/protocols/{protocol_id}/analyses/{analysis_id}"
        return _obj((await self._call("GET", path)).get("data"))

    async def _latest_analysis(self, protocol: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """The newest analysis made with the protocol's default parameter values.

        An analysis that start_program requested for other values must not decide whether the
        program is offered: a not-ok result for one bad value would hide it, an ok one would vouch
        for values nobody will use by default.
        """
        protocol_id = _id(protocol.get("id"), "protocol id")
        # Every start_program with other values adds an analysis: look far enough back that callers
        # cannot push the default one out of sight (newest first, so usually one request).
        for summary in reversed(_seq(protocol.get("analysisSummaries"))[-_ANALYSES_SCANNED:]):
            analysis = await self._analysis(protocol_id, _id(_obj(summary).get("id"), "analysis id"))
            values = [_obj(p) for p in _seq(analysis.get("runTimeParameters"))]
            if analysis.get("status") != "completed" or all(
                p.get("value") == p.get("default") for p in values
            ):
                return protocol_id, analysis
        return protocol_id, {}

    async def _wait_analysis(self, protocol_id: str, analysis_id: str) -> dict[str, Any]:
        deadline = self._deadline(self.options.analysis_wait_s)
        while True:
            analysis = await self._analysis(protocol_id, analysis_id)
            if analysis.get("status") == "completed":
                return analysis
            if self._passed(deadline):
                raise CommandTimeoutError(
                    f"the robot has not finished analysing protocol {protocol_id}",
                    hint="Analysis can take minutes; read programs later to see whether it is offered.",
                )
            await self._sleep(self.options.poll_interval_s)

    async def _resolve_program(
        self, program_name: str, parameters: Mapping[str, Any] | None
    ) -> tuple[str, dict[str, Any]]:
        """Protocol id and ok analysis of an allowed, stored program; parameters checked."""
        if program_name not in self.options.programs:
            raise InvalidParametersError(
                f"{_text(program_name, 100)!r} is not a program this lab allows",
                hint=f"Allowed programs: {', '.join(self.options.programs) or '(none)'}. Read programs; only "
                "an operator can add one (option 'programs').",
            )
        protocol = (await self._stored()).get(program_name)
        if protocol is None:
            raise InvalidParametersError(
                f"program {program_name!r} is allowed but not stored on the robot",
                hint="Upload it with upload_protocol (the file must be in the protocols directory).",
            )
        protocol_id, analysis = await self._latest_analysis(protocol)
        if not analysis:
            raise InterlockError(
                f"program {program_name!r}: none of the robot's newest {_ANALYSES_SCANNED} analyses of it "
                "was made with its default parameter values",
                hint="An operator must store it afresh (change the file, then upload_protocol) so that the "
                "robot analyses it with its defaults.",
            )
        if analysis.get("status") != "completed" or analysis.get("result") != "ok":
            raise InterlockError(
                f"program {program_name!r}: the robot's latest analysis is not ok "
                f"({_text(analysis.get('result') or analysis.get('status'), 40) or 'none'})",
                hint="Fix the protocol file and upload it again with upload_protocol.",
            )
        _check_parameters(program_name, analysis, parameters or {})
        return protocol_id, analysis

    def _describe(self, name: str, protocol: Mapping[str, Any], analysis: Mapping[str, Any]) -> str:
        return _text(". ".join(self._summary(name, protocol, analysis)), 2000)

    def _summary(self, name: str, protocol: Mapping[str, Any], analysis: Mapping[str, Any]) -> list[str]:
        """The stored protocol as the robot describes it, a line per fact (all text bounded)."""
        meta = _obj(protocol.get("metadata"))
        labware, pipettes, parameters, steps = _analysis_lists(analysis)
        parts = [f"Protocol file {name}"]
        for key, label in (("protocolName", "title"), ("author", "author"), ("description", "description")):
            if _text(meta.get(key), 300):
                parts.append(f'{label} (as its author wrote it): "{_text(meta.get(key), 300)}"')
        parts.append(f"pipettes: {', '.join(pipettes) or 'none'}")
        parts.append(f"labware: {', '.join(labware) or 'none'}")
        parts.append(f"run-time parameters: {'; '.join(parameters) or 'none'}")
        parts.append(f"{steps} steps in the robot's analysis")
        parts.append(f"stored as {_text(protocol.get('id'), 64)} on {_text(protocol.get('createdAt'), 40)}")
        return parts

    async def approval_context(self, command: str, params: Mapping[str, Any]) -> Sequence[str]:
        """For ``start_program``: the stored protocol's summary, which its name alone does not tell.

        The same facts ``programs`` reports - title, author and description as
        the protocol's author wrote them, pipettes, labware, run-time
        parameters, the number of steps and when it was stored - read from the
        robot (only ``GET`` requests).  Nothing for other commands, nor for a
        program that is not allowed or not stored: the request fails on that
        anyway.
        """
        if command != "start_program":
            return ()
        name = params.get("program_name")
        if not isinstance(name, str) or name not in self.options.programs:
            return ()
        protocol = (await self._stored()).get(name)
        if protocol is None:
            return ()
        _, analysis = await self._latest_analysis(protocol)
        return self._summary(name, protocol, analysis)

    async def programs(self) -> list[ProgramInfo]:
        stored = await self._stored()
        out: list[ProgramInfo] = []
        for name in self.options.programs:
            if name not in stored:
                continue
            _, analysis = await self._latest_analysis(stored[name])
            if analysis.get("status") == "completed" and analysis.get("result") == "ok":
                out.append(
                    {"program_name": name, "description": self._describe(name, stored[name], analysis)}
                )
        return out

    async def active_program(self) -> str | None:
        run_id, run = await self._current_run()
        if run_id is None or _status(run) in _TERMINAL:
            return None
        if run.get("protocolId") is None:
            # A run created without a protocol (another client's interactive run): something is active.
            return f"(run {run_id}, made without a stored protocol)"
        protocol_id = _id(run.get("protocolId"), "protocol id")
        protocol = _obj((await self._call("GET", f"/protocols/{protocol_id}")).get("data"))
        return _text(_main_file(protocol), 100) or f"(run {run_id} of protocol {protocol_id})"

    # -- running --------------------------------------------------------------

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Interlocks read from the robot: allowed program, no active run, E-stop, run states."""
        if command == "start_program":
            await self._resolve_program(str(params.get("program_name")), params.get("parameters"))
            await self._require_no_run()
            if await self.estop_engaged():
                raise InterlockError("the robot's E-stop is engaged", hint=_ESTOP_HINT)
        elif command == "home_gantry":
            await self._require_no_run()
        elif command in ("pause_run", "resume_run"):
            wanted = "running" if command == "pause_run" else "paused"
            run_id, run = await self._current_run()
            if run_id is None or _status(run) != wanted:
                raise InterlockError(
                    f"{command} needs a {wanted} run; the robot's current run is "
                    f"{_status(run) if run_id else 'none'}",
                    hint="Read run_status. A run stopped by an open door or waiting for error recovery needs a "
                    "person at the robot.",
                )
        elif command == "upload_protocol" and self.options.protocols_dir is None:
            raise InterlockError("uploading is switched off", hint="An operator must set protocols_dir.")

    async def start_program(
        self,
        program_name: str,
        parameters: dict[str, Any] | None = None,
        samples: list[Sample] | None = None,
        run_label: str | None = None,
    ) -> ProgramResult:
        """Create a run of the program, play it and follow it to its end."""
        stops = self._stops
        protocol_id, analysis = await self._resolve_program(program_name, parameters)
        await self._require_no_run()
        if parameters:
            # The ok analysis was made with the defaults: the robot must analyse these values too.
            reply = await self._post_once(
                f"/protocols/{protocol_id}/analyses",
                json={"data": {"runTimeParameterValues": parameters}},
                what=f"analysing {program_name} with the given parameters",
                check="programs",
            )
            summaries = _seq(reply.get("data"))
            analysis_id = _id(_obj(summaries[-1] if summaries else None).get("id"), "analysis id")
            analysis = await self._wait_analysis(protocol_id, analysis_id)
            if analysis.get("result") != "ok":
                errors = "; ".join(
                    _text(_obj(e).get("detail"), 200) for e in _seq(analysis.get("errors"))[:3]
                )
                raise InvalidParametersError(
                    f"with these parameters the robot's analysis of {program_name!r} is not ok: {errors or '-'}",
                    hint="Choose other values; read programs for the parameters' ranges.",
                )
        body: dict[str, Any] = {"protocolId": protocol_id}
        if parameters:
            body["runTimeParameterValues"] = parameters
        created = await self._post_once(
            "/runs", json={"data": body}, what=f"creating a run of {program_name}", check="run_status"
        )
        made = _obj(created.get("data"))
        run_id = _id(made.get("id"), "run id")
        if made.get("protocolId") != protocol_id or _status(made) != "idle":
            # Never press play on a run the robot describes as something else than what was asked for.
            raise CommunicationError(
                f"creating a run of {program_name}: the robot answered with run {run_id} of protocol "
                f"{_text(made.get('protocolId'), 64)!r} in status {_status(made)!r}; nothing was started",
                hint="Read run_status and active_program; check the robot's software version against "
                "docs/drivers/opentrons.md.",
                details={"run_id": run_id},
            )
        if self._stops != stops:
            with contextlib.suppress(LabmuxError):
                await self._stop_run(run_id)
            raise CommandStoppedError(
                f"a stop was requested while run {run_id} of {program_name} was being prepared; it was not "
                "started",
                hint="Find out who stopped the robot and why before starting it again.",
                details={"run_id": run_id},
            )
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            try:
                await self._post_once(
                    f"/runs/{run_id}/actions",
                    json={"data": {"actionType": "play"}},
                    what=f"starting run {run_id}",
                    check="run_status",
                )
            except (InterlockError, DeviceError):
                # Refused (E-stop, state): the run never started; stop it so that it does not block the robot.
                with contextlib.suppress(LabmuxError):
                    await self._stop_run(run_id)
                raise
            run = await self._follow(run_id, len(_seq(analysis.get("commands"))))
        except asyncio.CancelledError:
            # The robot does not stop by itself: ask it to, then let the cancellation through.
            with contextlib.suppress(LabmuxError):  # the lab's stop() runs next and reports the outcome
                await self._stop_run(run_id)
            raise
        except CommunicationError as exc:
            # The play went unanswered or the run was lost from sight. The lab calls stop() only for a
            # cancelled or timed-out job, not for a failed one, so a run left alone here would go on with
            # nobody following it: ask the robot to stop it, and say what came of that.
            try:
                after = await self._stop_run(run_id)
            except LabmuxError as stop_error:
                after = f"unknown (the stop request failed too: {stop_error.message})"
            confirmed = after in _TERMINAL
            raise type(exc)(
                f"{exc.message}. labmux then asked the robot to stop run {run_id}; "
                + (f"the robot reports it {after}" if confirmed else f"its status: {after}"),
                hint=exc.hint if confirmed else _STOP_HINT,
                details={**exc.details, "outcome": "unknown", "run_id": run_id, "run_status": after},
            ) from exc
        status = _status(run)
        if status == "succeeded":
            result: ProgramResult = {"run_id": run_id, "elapsed_s": (loop.time() - started) * self._scale}
            base = str(getattr(self._http, "base_url", "")).rstrip("/")
            files = [
                f for f in _seq(run.get("outputFileIds"))[:50] if isinstance(f, str) and _ID.fullmatch(f)
            ]
            if files:
                result["artifact_uris"] = [f"{base}/dataFiles/{f}/download" for f in files]
            return result
        texts = [
            f"{_text(_obj(e).get('errorType'), 60)}: {_text(_obj(e).get('detail'), 300)}"
            for e in _seq(run.get("errors"))[:3]
        ]
        first = _obj((_seq(run.get("errors")) or [None])[0])
        if status == "stopped" and not texts:
            # Stopped from elsewhere (stop_program, a stop of the device, the robot's own controls): the
            # run did not fail, and it must not look as if it had run to its end either.
            raise CommandStoppedError(
                f"run {run_id} of {program_name} was stopped on the robot before it finished",
                hint="The protocol ended part-way: labware and liquids may be in an intermediate state. A "
                "person should look at the deck before anything else runs on this robot.",
                details={"run_id": run_id, "run_status": status},
            )
        raise DeviceError(
            f"run {run_id} of {program_name} ended {status} on the robot"
            + (f": {'; '.join(texts)}" if texts else " (it was stopped before it finished)"),
            device_code=_text(first.get("errorCode"), 12) or None,
            hint="The protocol ended part-way: labware and liquids may be in an intermediate state. A person "
            "should look at the deck before anything else runs on this robot.",
            details={"run_id": run_id, "run_status": status},
        )

    async def _follow(self, run_id: str, steps: int) -> dict[str, Any]:
        """Poll the run until it is terminal, reporting progress; waits out states that need a person."""
        misses = 0
        while True:
            try:
                run = await self._get_run(run_id)
                misses = 0
            except CommunicationError as exc:
                misses += 1  # a status read may be repeated; three in a row means we lost the robot
                if misses >= 3:
                    raise OutcomeUnknownError(
                        f"lost track of run {run_id}: three status reads in a row failed ({exc.message}); "
                        "it may still be running",
                        hint="Read run_status; stop_program aborts the run.",
                        details={"outcome": "unknown", "run_id": run_id},
                    ) from None
                await self._sleep(self.options.poll_interval_s)
                continue
            status = _status(run)
            if status in _TERMINAL:
                return run
            meta: dict[str, Any] = {}
            with contextlib.suppress(CommunicationError, DeviceError):  # progress only: never ends the run
                path = f"/runs/{run_id}/commands"
                meta = _obj((await self._call("GET", path, params={"pageLength": 1})).get("meta"))
            done = meta.get("totalLength")
            fraction = (
                done / steps if steps and isinstance(done, int) and not isinstance(done, bool) else None
            )
            message = _NEEDS_PERSON.get(status, status)
            report_progress(None if fraction is None else min(fraction, 0.99), f"run {run_id}: {message}")
            await self._sleep(self.options.poll_interval_s)

    def _stop_wait_s(self) -> float:
        """How long a stop waits for ``stopped``: ``stop_wait_s``, within the lab's limit for a stop.

        In the robot's time (an emulated robot may run faster); 80 % of
        ``stop_timeout_s`` leaves the requests before and after the wait room.
        """
        return min(self.options.stop_wait_s, 0.8 * self.stop_timeout_s * self._scale)

    async def _stop_run(self, run_id: str) -> str:
        """Ask the robot to stop ``run_id``; return the status it reports by :meth:`_stop_wait_s`."""
        try:
            status = _status(await self._get_run(run_id))
            if status in _TERMINAL:
                return status
        except CommunicationError:
            pass  # the run cannot be seen: ask the robot to stop it all the same (stop is idempotent)
        with contextlib.suppress(InterlockError):  # already stopping or stopped: the status below tells
            await self._call("POST", f"/runs/{run_id}/actions", json={"data": {"actionType": "stop"}})
        deadline = self._deadline(self._stop_wait_s())
        while True:
            status = _status(await self._get_run(run_id))
            if status in _TERMINAL or self._passed(deadline):
                return status
            await self._sleep(min(self.options.poll_interval_s, 0.25))

    async def _stop_current_run(self) -> None:
        # Counted before the first request: a start_program between creating its run and pressing play
        # sees it and does not press play (the robot may leave an idle run idle on a stop).
        self._stops += 1
        run_id, run = await self._current_run()
        if run_id is None or _status(run) in _TERMINAL:
            return
        was = _status(run)
        status = await self._stop_run(run_id)
        if status in _TERMINAL or (was == "idle" and status == "idle"):
            return  # a run that never started cannot move anything
        raise DeviceError(
            f"the robot accepted the stop request for run {run_id}, but still reports {status!r} after "
            f"{self._stop_wait_s():g} s; it may still be moving",
            hint=_STOP_HINT,
            details={"run_id": run_id, "run_status": status},
        )

    async def stop_program(self) -> None:
        await self._stop_current_run()

    async def stop(self) -> None:
        """Stop the current run (confirmed), then refuse to claim safety while a homing move is under way."""
        await self._stop_current_run()
        moving = [
            c
            for c in map(_obj, _seq((await self._call("GET", "/commands")).get("data")))
            if c.get("commandType") == "home" and c.get("status") in ("queued", "running")
        ]
        if moving:
            raise DeviceError(
                "the robot is homing its gantry; that move cannot be halted from software", hint=_HOME_HINT
            )

    # -- device-specific commands ---------------------------------------------

    @command(risk=Risk.LOW, long_running=True)
    async def upload_protocol(
        self,
        file_name: Annotated[
            str,
            Field(
                pattern=_FILE,
                max_length=100,
                description="Bare name of a .py or .json protocol file in the lab's protocols directory.",
            ),
        ],
    ) -> UploadResult:
        """Send a protocol file from the lab's protocols directory to the robot and wait for its analysis.

        Moves nothing. Only files an operator put into the protocols directory can be sent; text written by
        a caller never is. The robot simulates the protocol and reports labware, pipettes, run-time
        parameters and errors. programs offers it only if the lab lists its name and the analysis is ok.
        Uploading the same file again is harmless: the robot recognises identical files.
        """
        if self.options.protocols_dir is None:
            raise InterlockError(
                "uploading is switched off on this robot", hint="An operator must set protocols_dir."
            )
        content = await asyncio.to_thread(
            _read_protocol, self.options.protocols_dir, file_name, self.options.max_protocol_bytes
        )
        body, content_type = _multipart(file_name, content)
        reply = await self._post_once(
            "/protocols",
            content=body,
            headers={"Content-Type": content_type},
            timeout_s=max(self._http.timeout_s, 60.0),
            what=f"uploading {file_name}",
            check="programs",
        )
        protocol = _obj(reply.get("data"))
        protocol_id = _id(protocol.get("id"), "protocol id")
        if _main_file(protocol) != file_name:
            raise CommunicationError(
                f"uploading {file_name}: the robot stored a protocol named {_text(_main_file(protocol), 100)!r}",
                hint="Read programs; check the robot's software version.",
            )
        summaries = _seq(protocol.get("analysisSummaries"))
        analysis_id = _id(_obj(summaries[-1] if summaries else None).get("id"), "analysis id")
        analysis = await self._wait_analysis(protocol_id, analysis_id)
        labware, pipettes, parameters, steps = _analysis_lists(analysis)
        result = _text(analysis.get("result"), 40) or "unknown"
        return {
            "program_name": file_name,
            "protocol_id": protocol_id,
            "analysis_result": result,
            "offered": result == "ok" and file_name in self.options.programs,
            "errors": [
                f"{_text(_obj(e).get('errorType'), 60)}: {_text(_obj(e).get('detail'), 300)}"
                for e in _seq(analysis.get("errors"))[:5]
            ],
            "labware": labware,
            "pipettes": pipettes,
            "parameters": parameters,
            "step_count": steps,
        }

    @command(
        risk=Risk.MODERATE,
        long_running=True,
        cancellable=False,
        checks=("Nobody is reaching into the robot and nothing loose is in the gantry's path",),
    )
    async def home_gantry(self) -> None:
        """Move the gantry and pipettes to their home positions.

        The gantry moves across the whole deck. Once started, homing cannot be halted from software - not
        by cancelling, not by stop: only the E-stop button (Flex) or the power switch stops it. Refused
        while a run is active.
        """
        await self._stateless(
            "home",
            {},
            check="run_status",
            hint="The robot refused to home; look at the robot for the reason.",
        )

    @command(risk=Risk.LOW, idempotent=True)
    async def set_lights(
        self, is_on: Annotated[bool, Q(description="true switches the rail lights on, false off.")]
    ) -> None:
        """Switch the robot's rail (deck) lights on or off."""
        reply = await self._post_once(
            "/robot/lights", json={"on": is_on}, what="switching the lights", check="lights_on"
        )
        if reply.get("on") is not is_on:
            raise DeviceError("the robot did not confirm the lights' new state", hint="Read lights_on.")

    async def _run_action(self, action: str, reached: frozenset[str]) -> RunControl:
        run_id, _ = await self._current_run()
        if run_id is None:
            raise InterlockError("there is no run on the robot", hint="Read run_status.")
        await self._post_once(
            f"/runs/{run_id}/actions",
            json={"data": {"actionType": action}},
            what=f"{action} of run {run_id}",
            check="run_status",
        )
        deadline = self._deadline(self.options.stop_wait_s)
        while True:
            status = _status(await self._get_run(run_id))
            if status in reached or self._passed(deadline):
                return {"run_id": run_id, "run_status": status, "confirmed": status in reached}
            await self._sleep(min(self.options.poll_interval_s, 0.25))

    @command(risk=Risk.LOW, allowed_while_busy=True)
    async def pause_run(self) -> RunControl:
        """Pause the running protocol after the step under way.

        The robot finishes its current step first, which can take a while: confirmed is false if it has
        not paused within a few seconds; read run_status. Heating and shaking modules keep going.
        """
        return await self._run_action("pause", frozenset({"paused"}) | _TERMINAL)

    @command(
        risk=Risk.MODERATE,
        allowed_while_busy=True,
        checks=("Nobody is reaching into the robot; the deck is as the protocol expects",),
    )
    async def resume_run(self) -> RunControl:
        """Resume a paused protocol run: the robot moves again.

        Only a run that is paused can be resumed here; a run stopped by an open door or waiting for error
        recovery needs a person at the robot.
        """
        return await self._run_action("play", frozenset({"running", "finishing"}) | _TERMINAL)

    # -- device-specific properties -------------------------------------------

    @prop
    async def run_status(self) -> str | None:
        """Status of the robot's current run (idle, running, paused, ..., succeeded, failed, stopped), or null."""
        run_id, run = await self._current_run()
        return None if run_id is None else _status(run)

    @prop
    async def lights_on(self) -> bool:
        """Whether the rail lights are on."""
        value = (await self._call("GET", "/robot/lights")).get("on")
        if not isinstance(value, bool):
            raise DeviceError(
                "the robot did not report its lights' state", hint="Check the robot's software version."
            )
        return value

    @prop
    async def door_open(self) -> bool | None:
        """Whether the front door is open (Flex); null where the robot does not report it (OT-2)."""
        if not self._flex:
            return None
        status = _obj((await self._call("GET", "/robot/door/status")).get("data")).get("status")
        if status not in ("open", "closed"):
            raise DeviceError(
                "the robot did not report its door's state", hint="Check the door at the robot."
            )
        return bool(status == "open")

    @prop
    async def estop_engaged(self) -> bool | None:
        """Whether the E-stop is pressed or not yet acknowledged (Flex); null on an OT-2 or with no E-stop attached."""
        if not self._flex:
            return None
        status = _obj((await self._call("GET", "/robot/control/estopStatus")).get("data")).get("status")
        if status == "notPresent":
            return None
        if status not in ("disengaged", "physicallyEngaged", "logicallyEngaged"):
            raise DeviceError(
                "the robot did not report its E-stop's state", hint="Check the E-stop at the robot."
            )
        return bool(status != "disengaged")

    @prop
    async def attached_pipettes(self) -> list[PipetteInfo]:
        """The pipettes on the robot's mounts."""
        out: list[PipetteInfo] = []
        if self._flex:
            # GET /instruments may refresh the robot's instrument state: not while a run moves.
            run_id, run = await self._current_run()
            if run_id is not None and _status(run) not in _TERMINAL | {"idle"}:
                raise InterlockError(
                    "pipettes are not read while a run is active", hint="Read it after the run."
                )
            for item in map(_obj, _seq((await self._call("GET", "/instruments")).get("data"))[:4]):
                if item.get("instrumentType") == "pipette":
                    out.append(
                        {
                            "mount": _text(item.get("mount"), 12),
                            "name": _text(item.get("instrumentName"), 60) or None,
                            "model": _text(item.get("instrumentModel"), 60) or None,
                        }
                    )
            return out
        body = await self._call("GET", "/pipettes", params={"refresh": "false"})
        for mount in ("left", "right"):
            entry = _obj(body.get(mount))
            out.append(
                {
                    "mount": mount,
                    "name": _text(entry.get("name"), 60) or None,
                    "model": _text(entry.get("model"), 60) or None,
                }
            )
        return out


# -- the modules ------------------------------------------------------------------


class _OpentronsModule(_OpentronsDevice):
    """A module on an Opentrons robot, driven through stateless commands."""

    Options = ModuleOptions
    options: ModuleOptions
    #: ``moduleType`` in ``GET /modules``.
    _module_type: ClassVar[str] = ""

    @classmethod
    def _prepare_emulator(cls, emulator: OpentronsEmulator, options: BaseModel) -> None:
        serial = getattr(options, "serial_number", None)
        if serial:
            emulator.module(cls._module_type)["serialNumber"] = serial

    def __init__(self, device_id: str, **kwargs: Any) -> None:
        super().__init__(device_id, **kwargs)
        self._module_identity: dict[str, Any] = {}

    async def on_connect(self) -> None:
        await super().on_connect()
        module = await self._module()
        self._module_identity = {
            "serial": _text(module.get("serialNumber"), 64),
            "model": _text(module.get("moduleModel"), 40),
            "firmware": _text(module.get("firmwareVersion"), 40),
        }

    async def identify(self) -> dict[str, Any]:
        """The module's ``serial``, ``model`` and ``firmware``, and the robot's identity."""
        return {**self._robot, **self._module_identity}

    async def _module(self) -> dict[str, Any]:
        """The configured module as ``GET /modules`` reports it now (its id can change on re-plugging)."""
        found = [
            m
            for m in map(_obj, _seq((await self._call("GET", "/modules")).get("data")))
            if m.get("moduleType") == self._module_type
        ]
        serial = self.options.serial_number
        if serial is not None:
            found = [m for m in found if m.get("serialNumber") == serial]
        if len(found) != 1:
            what = f"with serial number {serial}" if serial else "of this kind"
            raise DeviceError(
                f"{'no' if not found else len(found)} {self._module_type} {what} attached to the robot",
                hint="Check the module's USB and power cables; with several modules of one kind, set "
                "serial_number in the device's options.",
            )
        _id(found[0].get("id"), "module id")
        return found[0]

    async def _data(self) -> dict[str, Any]:
        return _obj((await self._module()).get("data"))

    async def _at_rest(self, idle: Callable[[Mapping[str, Any]], bool], starters: frozenset[str]) -> bool:
        """Whether there is nothing to switch off: the module reads idle *and* no command that would
        start it is still queued or running on the robot.

        The robot carries out stateless commands one after another, so a setpoint can wait behind a
        homing move while the module still reads idle; a stop that trusted that reading would return
        and the setpoint would take effect afterwards.
        """
        module = await self._module()
        if not idle(_obj(module.get("data"))):
            return False
        for item in map(_obj, _seq((await self._call("GET", "/commands")).get("data"))):
            if (
                item.get("commandType") in starters
                and item.get("status") in ("queued", "running")
                and _obj(item.get("params")).get("moduleId") == module.get("id")
            ):
                return False
        return True

    async def _send(self, command_type: str, *, check: str, hint: str, **params: Any) -> None:
        module = await self._module()
        await self._stateless(command_type, {"moduleId": module["id"], **params}, check=check, hint=hint)

    async def temperature_c(self) -> float:
        return _number((await self._data()).get("currentTemperature"), "temperature")

    async def target_temperature_c(self) -> float | None:
        value = (await self._data()).get("targetTemperature")
        return None if value is None else _number(value, "target temperature")


class OpentronsTemperatureModule(_OpentronsModule, TemperatureControl):
    """An Opentrons Temperature Module on an OT-2 or Flex, through the robot (experimental).

    Holds a block at 4 to 95 degC. stop() switches temperature control off. The robot refuses module
    commands while a protocol run is active: the run then controls the module.
    """

    driver = "opentrons.temperature_module"
    model = "Temperature Module"
    _module_type = "temperatureModuleType"
    limits = {"set_temperature": {"temperature_c": {"min": 4, "max": 95}}}
    unsupported_params = {"set_temperature": ["ramp_rate_c_min"]}

    async def set_temperature(self, temperature_c: float, ramp_rate_c_min: float | None = None) -> None:
        await self._send(
            "temperatureModule/setTargetTemperature",
            celsius=temperature_c,
            check="target_temperature_c",
            hint="The robot refused the setpoint; read target_temperature_c.",
        )

    async def stop_temperature_control(self) -> None:
        if await self._at_rest(
            lambda data: data.get("status") == "idle" and data.get("targetTemperature") is None,
            frozenset({"temperatureModule/setTargetTemperature"}),
        ):
            return  # nothing to switch off, and nothing on its way
        await self._send(
            "temperatureModule/deactivate", check="target_temperature_c", hint="Check the module."
        )

    async def stop(self) -> None:
        await self.stop_temperature_control()


#: Heater-shaker commands that start shaking or heating (see ``_OpentronsModule._at_rest``).
_SHAKE = frozenset({"heaterShaker/setAndWaitForShakeSpeed", "heaterShaker/setShakeSpeed"})
_HEAT = frozenset({"heaterShaker/setTargetTemperature"})


class OpentronsHeaterShaker(_OpentronsModule, TemperatureControl, Shaking):
    """An Opentrons Heater-Shaker Module on an OT-2 or Flex, through the robot (experimental).

    Heats to 37-95 degC and shakes at 200-3000 rpm with the labware latch closed. stop() stops shaking
    and switches heating off, and returns once the robot reports both done. The robot refuses module
    commands while a protocol run is active.
    """

    driver = "opentrons.heater_shaker"
    model = "Heater-Shaker Module"
    _module_type = "heaterShakerModuleType"
    limits = {
        "set_temperature": {"temperature_c": {"min": 37, "max": 95}},
        "start_shaking": {"speed_rpm": {"min": 200, "max": 3000}},
    }
    unsupported_params = {"set_temperature": ["ramp_rate_c_min"]}

    @staticmethod
    def _shaking(data: Mapping[str, Any]) -> bool:
        speed = data.get("currentSpeed")
        moving = isinstance(speed, int | float) and not isinstance(speed, bool) and speed > 0
        return moving or data.get("speedStatus") not in ("idle", None) or data.get("targetSpeed") is not None

    @staticmethod
    def _heating(data: Mapping[str, Any]) -> bool:
        return (
            data.get("temperatureStatus") not in ("idle", None) or data.get("targetTemperature") is not None
        )

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Shake only with the latch closed; open the latch only at rest."""
        if command == "start_shaking":
            latch = _text((await self._data()).get("labwareLatchStatus"), 40)
            if latch != "idle_closed":
                raise InterlockError(
                    f"the labware latch is not closed (the robot reports {latch or 'nothing'!r})",
                    hint="Check that the labware sits flat in its adapter, then call lock_plate.",
                )
        elif command == "unlock_plate" and not await self._at_rest(lambda d: not self._shaking(d), _SHAKE):
            raise InterlockError(
                "the heater-shaker is shaking, or a shake command is on its way",
                hint="Call stop_shaking first and wait until shaking_speed_rpm is 0.",
            )

    async def set_temperature(self, temperature_c: float, ramp_rate_c_min: float | None = None) -> None:
        await self._send(
            "heaterShaker/setTargetTemperature",
            celsius=temperature_c,
            check="target_temperature_c",
            hint="The robot refused the setpoint; read target_temperature_c.",
        )

    async def stop_temperature_control(self) -> None:
        if not await self._at_rest(lambda d: not self._heating(d), _HEAT):
            await self._send(
                "heaterShaker/deactivateHeater", check="target_temperature_c", hint="Check the module."
            )

    async def start_shaking(self, speed_rpm: float, duration_s: float | None = None) -> None:
        await self._send(
            "heaterShaker/setAndWaitForShakeSpeed",
            rpm=speed_rpm,
            check="shaking_speed_rpm",
            hint="The robot refused to shake. The labware latch must be closed (lock_plate) first.",
        )
        if duration_s is not None:
            await run_for(duration_s, then=self.stop_shaking, sleep=self._sleep, what="shaking")

    async def stop_shaking(self) -> None:
        if not await self._at_rest(lambda d: not self._shaking(d), _SHAKE):
            await self._send(
                "heaterShaker/deactivateShaker", check="shaking_speed_rpm", hint="Check the module."
            )

    async def lock_plate(self) -> None:
        await self._send(
            "heaterShaker/closeLabwareLatch", check="plate_locked", hint="Check the latch at the robot."
        )

    async def unlock_plate(self) -> None:
        await self._send(
            "heaterShaker/openLabwareLatch",
            check="plate_locked",
            hint="The robot refuses to open the latch while shaking: call stop_shaking first.",
        )

    async def stop(self) -> None:
        """Stop shaking and switch heating off; raises unless the robot confirmed both."""
        failures: list[LabmuxError] = []
        for step in (self.stop_shaking, self.stop_temperature_control):
            try:
                await step()
            except LabmuxError as exc:
                failures.append(exc)
        if failures:
            raise failures[0]

    async def shaking_speed_rpm(self) -> float:
        return _number((await self._data()).get("currentSpeed"), "shaking speed", 0, 10_000)

    async def plate_locked(self) -> bool:
        return bool((await self._data()).get("labwareLatchStatus") == "idle_closed")

    @prop
    async def labware_latch_state(self) -> str:
        """The latch as the robot reports it: idle_open, idle_closed, opening, closing or idle_unknown."""
        return _text((await self._data()).get("labwareLatchStatus"), 40) or "unknown"


# -- the emulator -----------------------------------------------------------------


_EMULATOR_DIRECTIVE = "# labmux-emulator:"
_STATELESS_TYPES = frozenset(
    {
        "home",
        "setRailLights",
        "temperatureModule/setTargetTemperature",
        "temperatureModule/deactivate",
        "heaterShaker/setTargetTemperature",
        "heaterShaker/setAndWaitForShakeSpeed",
        "heaterShaker/deactivateHeater",
        "heaterShaker/deactivateShaker",
        "heaterShaker/openLabwareLatch",
        "heaterShaker/closeLabwareLatch",
    }
)


_EPOCH = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
_STAMPS = itertools.count(1)


def _stamp() -> str:
    """A creation time: increasing, and independent of the wall clock."""
    return (_EPOCH + datetime.timedelta(milliseconds=next(_STAMPS))).isoformat()


def _public(item: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _err(status: int, error_id: str, detail: str, code: str = "4000") -> tuple[int, dict[str, Any]]:
    return status, {
        "errors": [{"id": error_id, "title": error_id, "detail": detail, "errorCode": code}],
        "links": {},
    }


class OpentronsEmulator:
    """A model of the robot-server HTTP API, for :meth:`OpentronsRobot.simulator` and tests.

    An :class:`~labmux.transports.http.EmulatedHttpTransport` handler.  Time runs
    ``time_scale`` times faster than the clock; everything is computed when a
    request arrives, so nothing runs in the background.

    A protocol's behaviour comes from a comment line in it::

        # labmux-emulator: {"steps": 5, "fail_at": 3, "door_at": 2, "analysis": "not-ok",
        #                   "parameters": [...], "labware": [...], "pipettes": [...]}

    ``metadata = {...}`` in a Python protocol is read with ``ast.literal_eval``
    (never executed).  The attributes below are switches for behaviour that
    could not be checked against a real robot; the docs list them.
    """

    def __init__(self, robot_model: str = "Flex", *, time_scale: float = 1.0) -> None:
        if robot_model not in ("OT-2", "Flex"):
            raise ConfigurationError(f"unknown robot model {robot_model!r}", hint="Use 'OT-2' or 'Flex'.")
        self.robot_model = robot_model
        self.time_scale = time_scale
        self._t0 = time.monotonic()
        self._ids = itertools.count(1)
        #: Seconds (emulated) per protocol step, per analysis, to finish, to stop, to home, door open.
        self.step_s, self.analysis_s, self.finish_s, self.stop_s, self.home_s, self.door_s = (
            1.0,
            2.0,
            0.5,
            2.0,
            5.0,
            3.0,
        )
        #: A stop request that never completes (``stop-requested`` for ever).
        self.stop_hangs = False
        #: After the door closes the run waits ``paused`` for a person (``False``) or resumes (``True``).
        self.door_resumes = False
        #: Answer mutating requests with 401, as a Flex with access control does.
        self.require_auth = False
        #: Status of ``GET /health`` (503 while the robot starts) and the API version it serves.
        self.health_status = 200
        self.served_version = "4"
        #: ``(method, path)`` pairs never answered; and pairs carried out but whose reply is lost.
        self.hang: set[tuple[str, str]] = set()
        self.lose_reply: set[tuple[str, str]] = set()
        #: Requests without a usable ``Opentrons-Version`` header.
        self.missing_version = 0
        self.lights = False
        self.door_open = False
        self.estop = "disengaged"
        self.protocols: dict[str, dict[str, Any]] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.current: str | None = None
        self.commands: list[dict[str, Any]] = []
        self._busy_until = 0.0
        self.modules: list[dict[str, Any]] = [
            {
                "id": "tm-0001",
                "serialNumber": "TDV21P20201230",
                "firmwareVersion": "v2.1.0",
                "hardwareRevision": "temp_deck_v21",
                "hasAvailableUpdate": False,
                "compatibleWithRobot": True,
                "moduleType": "temperatureModuleType",
                "moduleModel": "temperatureModuleV2",
                "usbPort": {"port": 1, "hub": False, "portGroup": "left", "path": "1.0/tty/ttyACM0/dev"},
                "_temp": 23.0,
                "_target": None,
                "_t": 0.0,
            },
            {
                "id": "hs-0001",
                "serialNumber": "HSM1T20220101",
                "firmwareVersion": "v1.0.5",
                "hardwareRevision": "heater_shaker_v1",
                "hasAvailableUpdate": False,
                "compatibleWithRobot": True,
                "moduleType": "heaterShakerModuleType",
                "moduleModel": "heaterShakerModuleV1",
                "usbPort": {"port": 2, "hub": False, "portGroup": "left", "path": "1.0/tty/ttyACM1/dev"},
                "_temp": 23.0,
                "_target": None,
                "_t": 0.0,
                "_latch": "idle_unknown",
                "_speed": 0.0,
            },
        ]

    def now(self) -> float:
        """Emulated seconds since the emulator was made."""
        return (time.monotonic() - self._t0) * self.time_scale

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids):04d}"

    def module(self, module_type: str) -> dict[str, Any]:
        """The emulated module of a ``moduleType`` (to change its serial number or state)."""
        return next(m for m in self.modules if m["moduleType"] == module_type)

    # -- protocols and analyses ----------------------------------------------

    def add_protocol(self, file_name: str, content: bytes) -> dict[str, Any]:
        """Store a protocol as an upload does, with its analysis already completed."""
        protocol = self._store(file_name, content)
        protocol["_analyses"][-1]["_ready"] = self.now()
        return protocol

    def _store(self, file_name: str, content: bytes) -> dict[str, Any]:
        text = content.decode("utf-8", "replace")
        plan: dict[str, Any] = {}
        meta: Any = {}
        errors: list[dict[str, Any]] = []
        for line in text.splitlines():
            if line.startswith(_EMULATOR_DIRECTIVE):
                try:
                    plan = _obj(json.loads(line[len(_EMULATOR_DIRECTIVE) :]))
                except ValueError:
                    plan = {}
        try:
            if file_name.endswith(".json"):
                meta = _obj(json.loads(text)).get("metadata", {})
            else:
                with warnings.catch_warnings():
                    # A protocol's own source warnings (an invalid escape sequence in a regex, say) are
                    # not the emulator's business: they would reach stderr, or fail the analysis where
                    # warnings are errors. The robot does not reject such a file either. Python 3.11
                    # reports an invalid escape sequence as a DeprecationWarning, 3.12 and later as a
                    # SyntaxWarning.
                    warnings.filterwarnings("ignore", category=SyntaxWarning)
                    warnings.filterwarnings("ignore", category=DeprecationWarning)
                    tree = ast.parse(text)
                for node in tree.body:
                    if isinstance(node, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "metadata" for t in node.targets
                    ):
                        meta = ast.literal_eval(node.value)
        except (SyntaxError, ValueError) as exc:
            errors.append({"errorType": "PythonParseError", "detail": str(exc)[:200], "errorCode": "4000"})
        protocol: dict[str, Any] = {
            "id": self._new_id("prot"),
            "createdAt": _stamp(),
            "files": [{"name": file_name, "role": "main"}],
            "protocolType": "json" if file_name.endswith(".json") else "python",
            "protocolKind": "standard",
            "robotType": "OT-3 Standard" if self.robot_model == "Flex" else "OT-2 Standard",
            "metadata": meta if isinstance(meta, dict) else {},
            "_content": content,
            "_plan": plan,
            "_errors": errors,
            "_analyses": [],
        }
        self._analyse(protocol, {})
        self.protocols[protocol["id"]] = protocol
        return protocol

    def _analyse(self, protocol: dict[str, Any], values: Mapping[str, Any]) -> None:
        plan = protocol["_plan"]
        errors = list(protocol["_errors"])
        if plan.get("analysis", "ok") != "ok":
            errors.append(
                {
                    "errorType": "ExceptionInProtocolError",
                    "detail": "emulated analysis error",
                    "errorCode": "4000",
                }
            )
        parameters = [
            dict(p, value=values.get(str(p.get("variableName")), p.get("default")))
            for p in map(_obj, _seq(plan.get("parameters")))
        ]
        if any(_obj(p).get("value") in plan.get("bad_values", []) for p in parameters):
            errors.append(
                {
                    "errorType": "ExceptionInProtocolError",
                    "detail": "emulated: value not usable",
                    "errorCode": "4000",
                }
            )
        protocol["_analyses"].append(
            {
                "id": self._new_id("ana"),
                "result": "not-ok" if errors else "ok",
                "robotType": protocol["robotType"],
                "errors": errors,
                "commands": [
                    {"id": f"c{i}", "commandType": "comment", "status": "succeeded"}
                    for i in range(int(plan.get("steps", 3)))
                ],
                "labware": plan.get(
                    "labware",
                    [{"id": "lw-1", "loadName": "opentrons_96_tiprack_300ul", "location": {"slotName": "1"}}],
                ),
                "pipettes": plan.get(
                    "pipettes", [{"id": "pip-1", "pipetteName": "p300_single_gen2", "mount": "left"}]
                ),
                "modules": [],
                "liquids": [],
                "runTimeParameters": parameters,
                "_values": dict(values),
                "_ready": self.now() + self.analysis_s,
            }
        )

    def _analysis_view(self, analysis: Mapping[str, Any], full: bool) -> dict[str, Any]:
        done = self.now() >= analysis["_ready"]
        if not full:
            return {"id": analysis["id"], "status": "completed" if done else "pending"}
        view = _public(analysis) if done else {"id": analysis["id"]}
        return {**view, "status": "completed" if done else "pending"}

    def _protocol_view(self, protocol: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **_public(protocol),
            "analyses": [],
            "analysisSummaries": [self._analysis_view(a, False) for a in protocol["_analyses"]],
        }

    def _upload(self, request: HttpRequest) -> tuple[int, dict[str, Any]]:
        head = f"Content-Type: {request.headers.get('Content-Type', '')}\r\n\r\n".encode("latin-1", "replace")
        message: Any = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + request.content)
        files: list[tuple[str, bytes]] = []
        if message.is_multipart():
            for part in message.iter_parts():
                if part.get_param("name", header="content-disposition") == "files" and part.get_filename():
                    files.append((str(part.get_filename()), bytes(part.get_payload(decode=True) or b"")))
        if len(files) != 1 or not files[0][0].endswith((".py", ".json")):
            return _err(422, "ProtocolFilesInvalid", "Expected one Python or JSON protocol file.")
        name, content = files[0]
        for protocol in self.protocols.values():
            if protocol["files"][0]["name"] == name and protocol["_content"] == content:
                return 200, {"data": self._protocol_view(protocol)}
        return 201, {"data": self._protocol_view(self._store(name, content))}

    # -- runs --------------------------------------------------------------

    def _active(self) -> bool:
        run = self.runs.get(self.current or "")
        return run is not None and run["status"] not in _TERMINAL

    def _advance(self, run: dict[str, Any]) -> None:
        now = self.now()
        elapsed, run["_t"] = now - run["_t"], now
        status = run["status"]
        if status == "running":
            target = run["_done"] + elapsed / self.step_s
            plan = run["_plan"]
            events = sorted(
                (at, kind)
                for kind, at in (
                    ("door", plan.get("door_at")),
                    ("fail", plan.get("fail_at")),
                    ("end", run["_steps"]),
                )
                if isinstance(at, int | float) and at >= run["_done"] and kind not in run["_fired"]
            )
            for at, kind in events:
                if target < at:
                    break
                run["_done"] = at
                run["_fired"].add(kind)
                if kind == "door":
                    run["status"], run["_until"], self.door_open = (
                        "blocked-by-open-door",
                        now + self.door_s,
                        True,
                    )
                elif kind == "fail":
                    run["status"], run["completedAt"] = "failed", _stamp()
                    run["errors"] = [
                        {
                            "id": "err-1",
                            "errorType": "PipetteOverpressure",
                            "errorCode": "3006",
                            "detail": "emulated failure at step " + str(at),
                            "errorInfo": {},
                            "wrappedErrors": [],
                        }
                    ]
                else:
                    run["status"], run["_until"] = "finishing", now + self.finish_s
                return
            run["_done"] = target
        elif status == "blocked-by-open-door" and now >= run["_until"]:
            self.door_open = False
            run["status"] = "running" if self.door_resumes else "paused"
        elif status == "stop-requested" and not self.stop_hangs and now >= run["_until"]:
            run["status"], run["completedAt"] = "stopped", _stamp()
        elif status == "finishing" and now >= run["_until"]:
            run["status"], run["completedAt"] = "succeeded", _stamp()

    def _create_run(self, body: Any) -> tuple[int, dict[str, Any]]:
        data = _obj(_obj(body).get("data"))
        if self._active():
            return _err(
                409, "RunAlreadyActive", "Cannot create a new run while another run is active.", "4001"
            )
        protocol = self.protocols.get(str(data.get("protocolId")))
        if protocol is None:
            return _err(
                404, "ProtocolNotFound", f"Protocol {_text(data.get('protocolId'), 40)} was not found."
            )
        values = _obj(data.get("runTimeParameterValues"))
        known = {p.get("variableName") for p in map(_obj, _seq(protocol["_plan"].get("parameters")))}
        if set(values) - known:
            return _err(422, "InvalidRequest", "Unknown run-time parameter.")
        run = {
            "id": self._new_id("run"),
            "ok": True,
            "createdAt": _stamp(),
            "status": "idle",
            "current": True,
            "actions": [],
            "errors": [],
            "pipettes": [],
            "modules": [],
            "labware": [],
            "labwareOffsets": [],
            "liquids": [],
            "runTimeParameters": [],
            "outputFileIds": [],
            "protocolId": protocol["id"],
            "_plan": protocol["_plan"],
            "_steps": int(protocol["_plan"].get("steps", 3)),
            "_done": 0.0,
            "_t": self.now(),
            "_fired": set(),
            "_until": 0.0,
            "_values": values,
        }
        for other in self.runs.values():
            other["current"] = False
        self.runs[run["id"]], self.current = run, run["id"]
        return 201, {"data": _public(run)}

    def _action(self, run: dict[str, Any], body: Any) -> tuple[int, dict[str, Any]]:
        action = _obj(_obj(body).get("data")).get("actionType")
        status = run["status"]
        if not run["current"]:
            return _err(409, "RunStopped", f"Run {run['id']} is not the current run.")
        if action == "play" and self.robot_model == "Flex" and self.estop != "disengaged":
            return _err(403, "EstopEngaged", "The E-stop is engaged.", "3008")
        allowed = {"play": ("idle", "paused"), "pause": ("running",), "stop": None}
        if action not in allowed:
            return _err(422, "InvalidRequest", "Unknown actionType.")
        rule = allowed[action]
        if (rule is not None and status not in rule) or (action == "stop" and status in _TERMINAL):
            return _err(409, "RunActionNotAllowed", f"Cannot {action} a run that is {status}.", "3000")
        if action == "play":
            run["status"] = "running"
        elif action == "pause":
            run["status"] = "paused"
        else:
            run["status"], run["_until"] = "stop-requested", self.now() + self.stop_s
        entry = {"id": self._new_id("act"), "createdAt": _stamp(), "actionType": action}
        run["actions"].append(entry)
        return 201, {"data": entry}

    # -- stateless commands and modules ----------------------------------------

    def _settle(self) -> None:
        now = self.now()
        for item in self.commands:
            if not item["_applied"] and now >= item["_end"]:
                item["_applied"] = True
                if item["_apply"] is not None:
                    item["_apply"]()
        for module in self.modules:
            step = (now - module["_t"]) * 0.5  # degrees per emulated second
            goal = module["_target"] if module["_target"] is not None else 23.0
            module["_temp"] = (
                goal
                if abs(goal - module["_temp"]) <= step
                else module["_temp"] + math.copysign(step, goal - module["_temp"])
            )
            module["_t"] = now

    def _module_view(self, module: Mapping[str, Any]) -> dict[str, Any]:
        target = module["_target"]
        data: dict[str, Any] = {"currentTemperature": round(module["_temp"], 2)}
        if target is not None:
            data["targetTemperature"] = target
        if module["moduleType"] == "temperatureModuleType":
            data["status"] = "idle" if target is None else "holding at target"
        else:
            speed = module["_speed"]
            data.update(
                status="running" if speed or target is not None else "idle",
                labwareLatchStatus=module["_latch"],
                speedStatus="holding at target" if speed else "idle",
                currentSpeed=speed,
                temperatureStatus="idle" if target is None else "holding at target",
            )
            if speed:
                data["targetSpeed"] = speed
        return {**_public(module), "data": data}

    def _stateless(
        self, command_type: str, params: dict[str, Any]
    ) -> tuple[float, Any, dict[str, Any] | None]:
        """Duration, effect and (for a refused command) the error of one stateless command."""
        if command_type == "home":
            return self.home_s, None, None
        if command_type == "setRailLights":
            on = bool(params.get("on"))
            return 0.0, lambda: setattr(self, "lights", on), None
        module = next((m for m in self.modules if m["id"] == params.get("moduleId")), None)
        prefix = (
            "temperatureModuleType"
            if command_type.startswith("temperatureModule/")
            else "heaterShakerModuleType"
        )
        if module is None or module["moduleType"] != prefix:
            return 0.0, None, {"errorType": "ModuleNotAttachedError", "detail": "No such module is attached."}
        kind = command_type.split("/")[1]

        def setter(**changes: Any) -> Any:
            return lambda: module.update(changes)

        if kind == "setTargetTemperature":
            celsius = params.get("celsius")
            low, high = (-9, 99) if prefix == "temperatureModuleType" else (0, 95)
            if not isinstance(celsius, int | float) or not low <= celsius <= high:
                return (
                    0.0,
                    None,
                    {
                        "errorType": "InvalidTargetTemperatureError",
                        "detail": f"Invalid temperature {celsius}.",
                    },
                )
            return 0.1, setter(_target=float(celsius)), None
        if kind in ("deactivate", "deactivateHeater"):
            return 0.1, setter(_target=None), None
        if kind == "setAndWaitForShakeSpeed":
            rpm = params.get("rpm")
            if module["_latch"] != "idle_closed":
                return (
                    0.0,
                    None,
                    {
                        "errorType": "CannotShakeWithLatchOpenError",
                        "detail": "Heater-Shaker cannot start shaking if the labware latch has not been set to closed.",
                    },
                )
            if not isinstance(rpm, int | float) or not 200 <= rpm <= 3000:
                return 0.0, None, {"errorType": "InvalidTargetSpeedError", "detail": f"Invalid speed {rpm}."}
            return 2.0, setter(_speed=float(rpm)), None
        if kind == "deactivateShaker":
            if module["_latch"] != "idle_closed":
                return (
                    0.0,
                    None,
                    {"errorType": "CannotShakeWithLatchOpenError", "detail": "Latch is not closed."},
                )
            return 2.0, setter(_speed=0.0), None
        if kind in ("openLabwareLatch", "closeLabwareLatch"):
            if module["_speed"]:
                return (
                    0.0,
                    None,
                    {"errorType": "CannotOpenLatchWhileShakingError", "detail": "Module is shaking."},
                )
            return 1.0, setter(_latch="idle_open" if kind.startswith("open") else "idle_closed"), None
        return 0.0, None, {"errorType": "UnexpectedProtocolError", "detail": "Not emulated."}

    def _command_view(self, item: Mapping[str, Any]) -> dict[str, Any]:
        now = self.now()
        status = item["_final"] if now >= item["_end"] else ("running" if now >= item["_start"] else "queued")
        view = {**_public(item), "status": status}
        if status != "failed":
            view.pop("error", None)
        return view

    async def _post_command(self, request: HttpRequest) -> tuple[int, dict[str, Any]]:
        data = _obj(_obj(request.json).get("data"))
        command_type, params = data.get("commandType"), _obj(data.get("params"))
        if command_type not in _STATELESS_TYPES:
            return _err(422, "InvalidRequest", "commandType is not allowed here.")
        run = self.runs.get(self.current or "")
        if run is not None and run["status"] not in _TERMINAL | {"idle"}:
            # Report sec. 1.4.5 [P]: a run blocks stateless commands once started; an idle one does not.
            return _err(409, "RunActive", "Cannot issue commands while a run is active.")
        duration, effect, error = self._stateless(str(command_type), params)
        now = self.now()
        start = max(now, self._busy_until)
        end = start + duration
        self._busy_until = end
        item: dict[str, Any] = {
            "id": self._new_id("cmd"),
            "key": self._new_id("key"),
            "commandType": command_type,
            "params": params,
            "intent": "setup",
            "createdAt": _stamp(),
            "_start": start,
            "_end": end if error is None else now,
            "_final": "failed" if error else "succeeded",
            "_apply": effect,
            "_applied": error is not None,
        }
        if error is not None:
            item["error"] = {
                "id": self._new_id("err"),
                "createdAt": _stamp(),
                "errorCode": "4000",
                "errorInfo": {},
                "wrappedErrors": [],
                **error,
            }
        self.commands.append(item)
        if request.params.get("waitUntilComplete") == "true":
            limit = request.params.get("timeout")
            wait = max(0.0, item["_end"] - now)
            if isinstance(limit, str) and limit.isdigit():
                wait = min(wait, int(limit) / 1000)
            await asyncio.sleep(wait / self.time_scale)
            self._settle()
        return 201, {"data": self._command_view(item)}

    # -- the handler --------------------------------------------------------

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        version = request.headers.get("Opentrons-Version", "").strip()
        key = (request.method, request.path)
        if not version:
            self.missing_version += 1
            status, body = _err(422, "InvalidRequest", "Opentrons-Version header is required.")
        elif version != "*" and (not version.isdigit() or int(version) < 2):
            self.missing_version += 1
            status, body = _err(400, "OutdatedAPIVersion", "Opentrons-Version must be at least 2.")
        elif self.require_auth and request.method != "GET":
            status, body = (
                401,
                {
                    "debugMessage": "Missing bearer token.",
                    "requiredScopes": ["robot_control.write"],
                    "providedScopes": [],
                },
            )
        else:
            if key in self.hang:
                await asyncio.Event().wait()
            self._settle()
            for run in self.runs.values():
                self._advance(run)
            status, body = await self._route(request)
            if key in self.lose_reply:
                await asyncio.Event().wait()
        headers = {"Opentrons-Version": self.served_version, "Opentrons-Min-Version": "2"}
        return HttpResponse.of_json(body, status, headers=headers)

    async def _route(self, request: HttpRequest) -> tuple[int, dict[str, Any]]:
        parts = request.path.strip("/").split("/")
        method = request.method
        flex = self.robot_model == "Flex"
        match method, parts:
            case "GET", ["health"]:
                if self.health_status != 200:
                    return self.health_status, {"message": "Robot is starting up."}
                return 200, {
                    "name": "emulated-flex" if flex else "emulated-ot2",
                    "robot_model": "OT-3 Standard" if flex else "OT-2 Standard",
                    "api_version": "10.1.0" if flex else "26.6.0",
                    "fw_version": "emulated",
                    "system_version": "emulated",
                    "robot_serial": "FLXA1020240101001" if flex else "OT2CEP20240101A01",
                    "maximum_protocol_api_version": [2, 31] if flex else [2, 28],
                    "minimum_protocol_api_version": [2, 15] if flex else [2, 0],
                    "links": {"apiLog": "/logs/api.log", "apiSpec": "/openapi.json"},
                }
            case "GET", ["robot", "lights"]:
                return 200, {"on": self.lights}
            case "POST", ["robot", "lights"]:
                self.lights = bool(_obj(request.json).get("on"))
                return 200, {"on": self.lights}
            case "GET", ["robot", "door", "status"] | ["robot", "control", "estopStatus"] if not flex:
                return _err(403, "NotSupportedOnOT2", "This endpoint is not supported on the OT-2.", "4003")
            case "GET", ["robot", "door", "status"]:
                return 200, {
                    "data": {
                        "status": "open" if self.door_open else "closed",
                        "doorRequiredClosedForProtocol": True,
                    }
                }
            case "GET", ["robot", "control", "estopStatus"]:
                return 200, {
                    "data": {
                        "status": self.estop,
                        "leftEstopPhysicalStatus": "disengaged",
                        "rightEstopPhysicalStatus": "notPresent",
                    }
                }
            case "GET", ["pipettes"]:
                return 200, {
                    "left": {
                        "model": "p300_single_v2.1",
                        "name": "p300_single_gen2",
                        "id": "P3HSV2120200101",
                        "mount_axis": "z",
                    },
                    "right": {"model": None, "name": None, "id": None, "mount_axis": "a"},
                }
            case "GET", ["instruments"]:
                return 200, {
                    "data": [
                        {
                            "mount": "left",
                            "instrumentType": "pipette",
                            "instrumentName": "p1000_single_flex",
                            "instrumentModel": "p1000_single_v3.6",
                            "serialNumber": "P1KSV3620240101",
                            "ok": True,
                        }
                    ],
                    "meta": {"cursor": 0, "totalLength": 1},
                }
            case "GET", ["modules"]:
                return 200, {
                    "data": [self._module_view(m) for m in self.modules],
                    "meta": {"cursor": 0, "totalLength": len(self.modules)},
                }
            case "POST", ["protocols"]:
                return self._upload(request)
            case "GET", ["protocols"]:
                return 200, {
                    "data": [self._protocol_view(p) for p in self.protocols.values()],
                    "meta": {"cursor": 0, "totalLength": len(self.protocols)},
                }
            case "GET", ["protocols", pid]:
                if pid not in self.protocols:
                    return _err(404, "ProtocolNotFound", f"Protocol {pid} was not found.")
                return 200, {"data": self._protocol_view(self.protocols[pid])}
            case "POST", ["protocols", pid, "analyses"] if pid in self.protocols:
                protocol = self.protocols[pid]
                values = _obj(_obj(_obj(request.json).get("data")).get("runTimeParameterValues"))
                fresh = protocol["_analyses"][-1]["_values"] != values
                if fresh:
                    self._analyse(protocol, values)
                return (201 if fresh else 200), {
                    "data": [self._analysis_view(a, False) for a in protocol["_analyses"]]
                }
            case "GET", ["protocols", pid, "analyses", aid] if pid in self.protocols:
                for analysis in self.protocols[pid]["_analyses"]:
                    if analysis["id"] == aid:
                        return 200, {"data": self._analysis_view(analysis, True)}
                return _err(404, "AnalysisNotFound", f"Analysis {aid} was not found.")
            case "POST", ["runs"]:
                return self._create_run(request.json)
            case "GET", ["runs"]:
                size = str(request.params.get("pageLength", "20"))
                runs = list(self.runs.values())[-int(size) if size.isdigit() and int(size) else -20 :]
                links = (
                    {"current": {"href": f"/runs/{self.current}", "meta": {"runId": self.current}}}
                    if self.current
                    else {}
                )
                return 200, {
                    "data": [_public(r) for r in runs],
                    "links": links,
                    "meta": {"cursor": 0, "totalLength": len(self.runs)},
                }
            case _, ["runs", rid, *_] if rid not in self.runs:
                return _err(404, "RunNotFound", f"Run {rid} was not found.")
            case "GET", ["runs", rid]:
                return 200, {"data": _public(self.runs[rid])}
            case "POST", ["runs", rid, "actions"]:
                return self._action(self.runs[rid], request.json)
            case "GET", ["runs", rid, "commands"]:
                run = self.runs[rid]
                return 200, {"data": [], "links": {}, "meta": {"cursor": 0, "totalLength": int(run["_done"])}}
            case "POST", ["commands"]:
                return await self._post_command(request)
            case "GET", ["commands"]:
                return 200, {
                    "data": [self._command_view(c) for c in self.commands],
                    "meta": {"cursor": 0, "totalLength": len(self.commands)},
                }
            case "GET", ["commands", cid]:
                for item in self.commands:
                    if item["id"] == cid:
                        return 200, {"data": self._command_view(item)}
                return _err(404, "StatelessCommandNotFound", f"Command {cid} was not found.")
        return _err(404, "RouteNotFound", "Not found.")
