"""Types and helpers shared by the standard capabilities.

Anything that several capabilities must agree on lives here, so that a well
is named the same way by a pipetting robot, a plate reader and a dispenser.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StringConstraints, WithJsonSchema

from labmux.errors import InvalidParametersError

__all__ = [
    "LABEL_MAX_CHARS",
    "NAME_MAX_CHARS",
    "PLATE_LAYOUTS",
    "WELL_PATTERN",
    "Label",
    "Name",
    "PlateFormat",
    "ProgramSetting",
    "ProgramSettings",
    "Well",
    "Wells",
    "check_wells",
    "plate_wells",
    "row_label",
    "well_position",
]

#: Row letter(s) followed by a 1-based column number: ``A1``, ``H12``, ``P24``, ``AF48``.
WELL_PATTERN = r"^[A-Z]{1,2}[1-9][0-9]?$"

#: The name of one well of a microplate.  Rows are letters from the top
#: (``A``..``Z``, then ``AA``..``AF`` on 1536-well plates), columns are numbers
#: from the left, starting at 1, without leading zeros.
Well = Annotated[str, StringConstraints(pattern=WELL_PATTERN)]

#: A non-empty list of wells.  Order matters: operations visit wells in the
#: order given.
Wells = Annotated[list[Well], Field(min_length=1, max_length=1536)]

#: Longest name a caller may send from a device's own vocabulary - a slot, a location, a channel, a
#: kind of labware - or of its own (a labware or sample id).  Real names are far shorter; the bound
#: keeps a call that is accepted from putting kilobytes into the audit log, which keeps every
#: parameter of every request.
NAME_MAX_CHARS = 100
#: Longest free text a caller writes: a program's name, a label for a run.
LABEL_MAX_CHARS = 200

#: A name from a device's vocabulary, or the lab's own name for a thing (see ``NAME_MAX_CHARS``).
Name = Annotated[str, StringConstraints(max_length=NAME_MAX_CHARS)]
#: A short free text (see ``LABEL_MAX_CHARS``).
Label = Annotated[str, StringConstraints(max_length=LABEL_MAX_CHARS)]


def _program_setting(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)) or (isinstance(value, str) and len(value) > LABEL_MAX_CHARS):
        raise ValueError(
            f"a program setting is a number, true/false or a text of at most {LABEL_MAX_CHARS} characters"
        )
    return value


#: One setting of a stored program: a number, true/false or a short text, in the program's own units -
#: which is why its schema names no type (a typed number would need an ``x-unit``, and only the
#: program knows it) and bounds it instead: no object or list, no text over ``LABEL_MAX_CHARS``.
ProgramSetting = Annotated[
    Any,
    WithJsonSchema({"not": {"type": ["object", "array"]}, "maxLength": LABEL_MAX_CHARS}),
    AfterValidator(_program_setting),
]
#: Settings of a stored program under the program's own names: at most 50 of them.
ProgramSettings = Annotated[dict[Name, ProgramSetting], Field(max_length=50)]

#: Number of wells of an SBS/ANSI-format microplate.
PlateFormat = Literal[6, 12, 24, 48, 96, 384, 1536]

#: ``{plate format: (rows, columns)}``.
PLATE_LAYOUTS: dict[int, tuple[int, int]] = {
    6: (2, 3),
    12: (3, 4),
    24: (4, 6),
    48: (6, 8),
    96: (8, 12),
    384: (16, 24),
    1536: (32, 48),
}

_WELL_RE = re.compile(r"^([A-Z]{1,2})([1-9][0-9]?)$")


def row_label(index: int) -> str:
    """Letter(s) of the row with zero-based ``index``: 0 is ``A``, 25 ``Z``, 26 ``AA``.

    >>> [row_label(i) for i in (0, 7, 25, 26, 31)]
    ['A', 'H', 'Z', 'AA', 'AF']
    """
    if index < 0 or index >= 26 * 27:
        raise ValueError(f"row index out of range: {index}")
    if index < 26:
        return chr(ord("A") + index)
    return chr(ord("A") + index // 26 - 1) + chr(ord("A") + index % 26)


def well_position(well: str) -> tuple[int, int]:
    """Zero-based ``(row, column)`` of a well name.

    >>> well_position("A1"), well_position("H12"), well_position("AF48")
    ((0, 0), (7, 11), (31, 47))
    """
    match = _WELL_RE.match(well)
    if match is None:
        raise InvalidParametersError(
            f"{well!r} is not a well name",
            hint="Use the row letter(s) and the column number, e.g. 'A1', 'H12' or 'P24'.",
        )
    letters, column = match.groups()
    row = (
        ord(letters) - ord("A")
        if len(letters) == 1
        else (ord(letters[0]) - ord("A") + 1) * 26 + ord(letters[1]) - ord("A")
    )
    return row, int(column) - 1


def plate_wells(plate_format: int) -> list[str]:
    """Every well of a plate, row by row: ``A1, A2, ... A12, B1, ...``.

    >>> plate_wells(6)
    ['A1', 'A2', 'A3', 'B1', 'B2', 'B3']
    """
    try:
        rows, columns = PLATE_LAYOUTS[plate_format]
    except KeyError:
        raise InvalidParametersError(
            f"{plate_format!r} is not a supported plate format",
            hint=f"Supported formats: {', '.join(str(f) for f in PLATE_LAYOUTS)}.",
        ) from None
    return [f"{row_label(r)}{c + 1}" for r in range(rows) for c in range(columns)]


def check_wells(wells: Iterable[str], plate_format: int) -> list[str]:
    """Return ``wells`` as a list after checking that each exists on the plate.

    Drivers call this before moving anything, so that ``H13`` on a 96-well
    plate is refused with a clear message instead of becoming a crash.
    """
    try:
        rows, columns = PLATE_LAYOUTS[plate_format]
    except KeyError:
        raise InvalidParametersError(
            f"{plate_format!r} is not a supported plate format",
            hint=f"Supported formats: {', '.join(str(f) for f in PLATE_LAYOUTS)}.",
        ) from None
    out = list(wells)
    outside = [w for w in out if not (well_position(w)[0] < rows and well_position(w)[1] < columns)]
    if outside:
        shown = ", ".join(outside[:8]) + (" ..." if len(outside) > 8 else "")
        raise InvalidParametersError(
            f"a {plate_format}-well plate has no well {shown}",
            hint=f"It has rows A to {row_label(rows - 1)} and columns 1 to {columns}.",
        )
    return out
