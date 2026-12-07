"""The steps of the filmed demonstration's scenario, in one place.

The scenario is a two-fold dilution series of a dye along row A of a 96-well
plate on the demo bench's liquid handler, read for absorbance at 450 and 600 nm
on the plate reader.  The second half changes the saved automation: the series
runs over the whole row (twelve wells instead of eight) and the plate is shaken
in the reader for a minute before it is read.

Why this change and not another dilution factor: the simulated plate reader
does not see what the liquid handler pipetted (the simulated instruments do not
share samples).  Every plate it reads looks like a two-fold series along each
row.  A three-fold series would therefore read as two-fold, and the screen
would show numbers that contradict the plan.  Twelve wells instead of eight is
a change the readings do follow.

The steps are exactly what ``run_protocol`` takes.  ``rehearse.py`` and the
script for the scripted model (``script.py``) use them; so can a person who
wants to paste them into ``labmux call run_protocol``.
"""

from __future__ import annotations

from typing import Any

__all__ = ["DECK", "PROTOCOL_NAME", "SECOND_NAME", "first_steps", "second_steps", "wells"]

#: The name of the protocol (shown on the job) in the first and second half.
PROTOCOL_NAME = "Dye dilution series, row A"
SECOND_NAME = "Dye dilution series, row A, 12 wells, shaken"

#: What the liquid handler's notes say is on its deck.
DECK = (
    ("1", "tiprack_96_300ul"),
    ("2", "tiprack_96_20ul"),
    ("3", "tuberack_24_1500ul"),
    ("4", "plate_96_flat_360ul"),
    ("5", "plate_96_pcr_200ul"),
)


def wells(count: int) -> list[str]:
    """``A1`` ... ``A<count>``."""
    return [f"A{n}" for n in range(1, count + 1)]


def _series(count: int) -> list[dict[str, Any]]:
    row = wells(count)
    deck: list[dict[str, Any]] = [
        {
            "device": "liquid_handler",
            "command": "load_labware",
            "params": {"slot": slot, "labware_type": labware},
            "label": f"declare slot {slot}",
        }
        for slot, labware in DECK
    ]
    return [
        *deck,
        {
            "device": "liquid_handler",
            "command": "transfer",
            "params": {
                "source_slot": "3",
                "source_wells": ["A2"] * (count - 1),
                "dest_slot": "4",
                "dest_wells": row[1:],
                "volume_ul": 100,
                "new_tip": "once",
            },
            "label": f"100 uL buffer into A2-A{count}",
        },
        {
            "device": "liquid_handler",
            "command": "transfer",
            "params": {
                "source_slot": "3",
                "source_wells": ["A1"],
                "dest_slot": "4",
                "dest_wells": ["A1"],
                "volume_ul": 200,
            },
            "label": "200 uL dye stock into A1",
        },
        {
            "device": "liquid_handler",
            "command": "transfer",
            "params": {
                "source_slot": "4",
                "source_wells": row[:-1],
                "dest_slot": "4",
                "dest_wells": row[1:],
                "volume_ul": 100,
                "mix_after_count": 3,
            },
            "label": "two-fold series: 100 uL along the row, mixed 3 times",
        },
        {"device": "plate_reader", "command": "open_door", "label": "open the reader's drawer"},
        {"device": "plate_reader", "command": "close_door", "label": "close the drawer"},
    ]


def _read(count: int) -> dict[str, Any]:
    return {
        "device": "plate_reader",
        "command": "read_absorbance",
        "params": {"wavelengths_nm": [450, 600], "wells": wells(count)},
        "label": "absorbance at 450 nm (dye) and 600 nm (background)",
    }


def first_steps() -> list[dict[str, Any]]:
    """The first half: eight wells, read at once."""
    return [*_series(8), _read(8)]


def second_steps() -> list[dict[str, Any]]:
    """The second half: twelve wells, shaken in the reader for a minute, then read."""
    shake = {
        "device": "plate_reader",
        "command": "start_shaking",
        "params": {"speed_rpm": 600, "duration_s": 60},
        "label": "shake 1 min at 600 rpm",
    }
    return [*_series(12), shake, _read(12)]
