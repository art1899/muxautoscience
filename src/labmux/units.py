"""Unit conventions.

labmux never passes a bare number whose unit has to be guessed.  Every numeric
parameter and property carries its unit twice: in its *name* as a suffix
(``temperature_c``, ``speed_rpm``, ``volume_ul``) and in its JSON Schema as
``x-unit``.  The suffix is what keeps a language model from sending 310 (kelvin)
where 37 (Celsius) was meant; ``x-unit`` is what programs read.

Unit strings are short ASCII spellings chosen to be unambiguous to people and to
models.  :data:`UCUM` maps them to UCUM codes for systems that need those.
"""

from __future__ import annotations

__all__ = [
    "DIMENSIONLESS",
    "DIMENSIONLESS_SUFFIXES",
    "UCUM",
    "UNIT_SUFFIXES",
    "conversion_note",
    "unit_for_name",
]

#: ``x-unit`` value for numbers that have no unit (counts, indices, ratios).
DIMENSIONLESS = "1"

#: Name endings that mark a number as dimensionless.
DIMENSIONLESS_SUFFIXES: tuple[str, ...] = ("_count", "_index", "_ratio", "_factor", "_gain", "_format")

#: Name suffix -> unit.  Longer suffixes win (``_ml_min`` before ``_min``).
UNIT_SUFFIXES: dict[str, str] = {
    # temperature
    "_c": "degC",
    "_k": "K",
    "_c_s": "degC/s",
    "_c_min": "degC/min",
    # time
    "_ms": "ms",
    "_s": "s",
    "_min": "min",
    "_h": "h",
    # rotation and force
    "_rpm": "rpm",
    "_xg": "xg",
    "_hz": "Hz",
    "_khz": "kHz",
    # volume
    "_nl": "nL",
    "_ul": "uL",
    "_ml": "mL",
    "_l": "L",
    # flow
    "_ul_s": "uL/s",
    "_ul_min": "uL/min",
    "_ml_s": "mL/s",
    "_ml_min": "mL/min",
    "_l_min": "L/min",
    "_sccm": "sccm",
    # mass
    "_ug": "ug",
    "_mg": "mg",
    "_g": "g",
    "_kg": "kg",
    # length and motion
    "_nm": "nm",
    "_um": "um",
    "_mm": "mm",
    "_cm": "cm",
    "_m": "m",
    "_mm_s": "mm/s",
    "_deg": "deg",
    "_px": "px",
    # pressure
    "_pa": "Pa",
    "_kpa": "kPa",
    "_mbar": "mbar",
    "_bar": "bar",
    "_psi": "psi",
    "_mbar_s": "mbar/s",
    # electrical
    "_uv": "uV",
    "_mv": "mV",
    "_v": "V",
    "_ua": "uA",
    "_ma": "mA",
    "_a": "A",
    "_w": "W",
    "_ohm": "ohm",
    "_us_cm": "uS/cm",
    "_ms_cm": "mS/cm",
    "_per_cm": "1/cm",
    # chemistry, optical and concentration
    "_ph": "pH",
    "_au": "AU",
    "_rfu": "RFU",
    "_rlu": "RLU",
    "_pct": "%",
    "_ppm": "ppm",
    "_mm_hg": "mmHg",
}

#: labmux unit string -> UCUM code (https://ucum.org).
UCUM: dict[str, str] = {
    "degC": "Cel",
    "K": "K",
    "degC/s": "Cel/s",
    "degC/min": "Cel/min",
    "ms": "ms",
    "s": "s",
    "min": "min",
    "h": "h",
    "rpm": "{rpm}",
    "xg": "[g]",
    "Hz": "Hz",
    "kHz": "kHz",
    "nL": "nL",
    "uL": "uL",
    "mL": "mL",
    "L": "L",
    "uL/s": "uL/s",
    "uL/min": "uL/min",
    "mL/s": "mL/s",
    "mL/min": "mL/min",
    "L/min": "L/min",
    "sccm": "{sccm}",
    "ug": "ug",
    "mg": "mg",
    "g": "g",
    "kg": "kg",
    "nm": "nm",
    "um": "um",
    "mm": "mm",
    "cm": "cm",
    "m": "m",
    "mm/s": "mm/s",
    "deg": "deg",
    "px": "{pixel}",
    "Pa": "Pa",
    "kPa": "kPa",
    "mbar": "mbar",
    "bar": "bar",
    "psi": "[psi]",
    "mbar/s": "mbar/s",
    "uV": "uV",
    "mV": "mV",
    "V": "V",
    "uA": "uA",
    "mA": "mA",
    "A": "A",
    "W": "W",
    "ohm": "Ohm",
    "uS/cm": "uS/cm",
    "mS/cm": "mS/cm",
    "1/cm": "/cm",
    "pH": "[pH]",
    "AU": "{AU}",
    "RFU": "{RFU}",
    "RLU": "{RLU}",
    "%": "%",
    "ppm": "[ppm]",
    "mmHg": "mm[Hg]",
    DIMENSIONLESS: "1",
}

_SUFFIXES_LONGEST_FIRST = sorted(UNIT_SUFFIXES, key=len, reverse=True)


def unit_for_name(name: str) -> str | None:
    """Unit implied by a parameter or property name, or ``None``.

    >>> unit_for_name("flow_rate_ml_min")
    'mL/min'
    >>> unit_for_name("duration_s")
    's'
    >>> unit_for_name("cycle_count")
    '1'
    >>> unit_for_name("well") is None
    True
    """
    lowered = name.lower()
    for suffix in DIMENSIONLESS_SUFFIXES:
        if lowered.endswith(suffix) or lowered == suffix[1:]:
            return DIMENSIONLESS
    for suffix in _SUFFIXES_LONGEST_FIRST:
        if lowered.endswith(suffix) and len(lowered) > len(suffix):
            return UNIT_SUFFIXES[suffix]
    return None


#: Units that differ from another of the same quantity by a factor: ``unit -> (quantity, size)``.
_SCALES: dict[str, tuple[str, float]] = {
    "ms": ("time", 0.001),
    "s": ("time", 1.0),
    "min": ("time", 60.0),
    "h": ("time", 3600.0),
    "nL": ("volume", 1e-9),
    "uL": ("volume", 1e-6),
    "mL": ("volume", 1e-3),
    "L": ("volume", 1.0),
    "uL/s": ("flow", 1e-6),
    "uL/min": ("flow", 1e-6 / 60),
    "mL/s": ("flow", 1e-3),
    "mL/min": ("flow", 1e-3 / 60),
    "L/min": ("flow", 1.0 / 60),
    "ug": ("mass", 1e-9),
    "mg": ("mass", 1e-6),
    "g": ("mass", 1e-3),
    "kg": ("mass", 1.0),
    "nm": ("length", 1e-9),
    "um": ("length", 1e-6),
    "mm": ("length", 1e-3),
    "cm": ("length", 1e-2),
    "m": ("length", 1.0),
    "Hz": ("frequency", 1.0),
    "kHz": ("frequency", 1e3),
    "Pa": ("pressure", 1.0),
    "kPa": ("pressure", 1e3),
    "mbar": ("pressure", 100.0),
    "bar": ("pressure", 1e5),
    "uV": ("voltage", 1e-6),
    "mV": ("voltage", 1e-3),
    "V": ("voltage", 1.0),
    "uA": ("current", 1e-6),
    "mA": ("current", 1e-3),
    "A": ("current", 1.0),
    "uS/cm": ("conductivity", 1e-6),
    "mS/cm": ("conductivity", 1e-3),
}

#: Name endings that say a temperature is in Fahrenheit (not a labmux unit: never in a schema).
_FAHRENHEIT_SUFFIXES = ("_f", "_degf", "_fahrenheit")


def conversion_note(name: str, other: str, other_unit: str | None) -> str:
    """What to say when ``name`` was given and ``other`` (in ``other_unit``) is what was meant.

    Suggesting a parameter of another unit by its name alone turns 5 minutes
    into 5 seconds when the caller just renames it.  Empty when ``other`` has
    no unit or the units agree; otherwise ``"note: duration_s is in s, not min:
    convert the value (1 min = 60 s)"`` - the factor where the two convert by
    one, the formula from Fahrenheit, or just the target unit where the given
    name does not say its unit.
    """
    if not other_unit or other_unit == DIMENSIONLESS:
        return ""
    lowered = name.lower()
    given = "degF" if lowered.endswith(_FAHRENHEIT_SUFFIXES) else unit_for_name(name)
    if given == other_unit:
        return ""
    if given is None or given == DIMENSIONLESS:
        return f"note: {other} is in {other_unit}; give the value in {other_unit}"
    if given == "degF" and other_unit == "degC":
        how = " (degC = (degF - 32) x 5/9)"
    elif given in _SCALES and other_unit in _SCALES and _SCALES[given][0] == _SCALES[other_unit][0]:
        how = f" (1 {given} = {_SCALES[given][1] / _SCALES[other_unit][1]:g} {other_unit})"
    else:
        how = ""
    return f"note: {other} is in {other_unit}, not {given}: convert the value{how}"
