"""JSON Schema helpers.

The rule that keeps labmux honest: *the schema a caller is shown is the schema
that is enforced*.  A command's parameter schema is generated once, narrowed by
the driver's and the site's limits, published in the device descriptor, and
then used - unchanged - to validate every call before it can reach hardware.
"""

from __future__ import annotations

import contextlib
import copy
import difflib
import json
import math
from collections.abc import Iterable, Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.exceptions import ValidationError as _JsonSchemaValidationError

from labmux.errors import ConfigurationError, InvalidParametersError
from labmux.units import DIMENSIONLESS, conversion_note, unit_for_name

__all__ = [
    "SchemaValidator",
    "annotate_tree",
    "annotate_units",
    "apply_defaults",
    "carries_numbers",
    "clean_schema",
    "empty_params_schema",
    "json_safe",
    "narrow_params",
    "numbers_without_unit",
    "remove_params",
    "schema_unit",
    "value_excerpt",
]

_NUMERIC = ("number", "integer")
_LIMIT_KEYS = frozenset({"min", "max", "allowed"})
#: Containers nested deeper than this are not followed by the walkers here:
#: nothing an instrument or a caller legitimately sends is, and following
#: them would exhaust the stack (a ``RecursionError`` instead of an answer).
_MAX_DEPTH = 64
#: What :func:`json_safe` puts where it stops following.
_TOO_DEEP = "(nested too deeply)"


def empty_params_schema() -> dict[str, Any]:
    """Schema of a command that takes no parameters."""
    return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


# --------------------------------------------------------------------------
# normalisation


def clean_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Return a self-contained copy: ``$ref`` inlined, generated titles dropped."""
    root = copy.deepcopy(dict(schema))
    defs = root.pop("$defs", {})
    cleaned: dict[str, Any] = _clean(root, defs, ())
    return cleaned


def _clean(node: Any, defs: Mapping[str, Any], stack: tuple[str, ...]) -> Any:
    if isinstance(node, list):
        return [_clean(item, defs, stack) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        ref = node["$ref"]
        prefix = "#/$defs/"
        if not isinstance(ref, str) or not ref.startswith(prefix):
            raise ConfigurationError(f"unsupported $ref in schema: {ref!r}")
        name = ref[len(prefix) :]
        if name in stack:
            raise ConfigurationError(
                f"recursive type {name!r} cannot be used in a command or property schema"
            )
        if name not in defs:
            raise ConfigurationError(f"dangling $ref in schema: {ref!r}")
        merged = copy.deepcopy(defs[name])
        merged.update({k: v for k, v in node.items() if k != "$ref"})
        return _clean(merged, defs, (*stack, name))

    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "title" and isinstance(value, str):
            continue  # pydantic's auto-generated titles are noise for a reader
        if key in ("properties", "patternProperties", "$defs") and isinstance(value, dict):
            out[key] = {name: _clean(sub, defs, stack) for name, sub in value.items()}
        elif key in ("enum", "const", "default", "examples", "required"):
            out[key] = copy.deepcopy(value)  # data, not schema: leave untouched
        else:
            out[key] = _clean(value, defs, stack)
    return out


def _numeric_branches(node: dict[str, Any]) -> list[dict[str, Any]]:
    """The sub-schemas of ``node`` that describe a number.

    Looks through ``X | None`` and into the items of a list, so that a limit on
    ``wavelengths_nm`` applies to every wavelength in it.
    """
    out: list[dict[str, Any]] = []
    kind = node.get("type")
    if kind in _NUMERIC or (isinstance(kind, list) and any(k in _NUMERIC for k in kind)):
        out.append(node)
    items = node.get("items")
    if isinstance(items, dict):
        out.extend(_numeric_branches(items))
    for key in ("anyOf", "oneOf"):
        for branch in node.get(key, ()):
            if isinstance(branch, dict):
                out.extend(_numeric_branches(branch))
    return out


def carries_numbers(node: dict[str, Any]) -> bool:
    """Whether the value described by ``node`` is a number, a list of numbers or a map of numbers."""
    if _numeric_branches(node):
        return True
    for key in ("anyOf", "oneOf"):
        if any(isinstance(b, dict) and carries_numbers(b) for b in node.get(key, ())):
            return True
    if "properties" in node:
        return False
    extra = node.get("additionalProperties")
    if isinstance(extra, dict) and carries_numbers(extra):
        return True
    patterns = node.get("patternProperties")
    return isinstance(patterns, dict) and any(
        isinstance(sub, dict) and carries_numbers(sub) for sub in patterns.values()
    )


def schema_unit(node: Mapping[str, Any]) -> str | None:
    """The unit recorded in a schema node, or ``None`` (also for dimensionless)."""
    unit = node.get("x-unit")
    if isinstance(unit, str) and unit and unit != DIMENSIONLESS:
        return unit
    return None


def annotate_units(name: str, node: dict[str, Any]) -> dict[str, Any]:
    """Make the unit of a numeric value explicit, in place.

    Fills ``x-unit`` from the name suffix when the author did not give one, and
    appends the unit to the description so that it is visible wherever the
    description is shown.  Lists and maps of numbers (``wavelengths_nm``,
    ``absorbance_au`` keyed by well) carry the unit of their elements.
    """
    if not carries_numbers(node):
        return node
    if "x-unit" not in node:
        inferred = unit_for_name(name)
        if inferred:
            node["x-unit"] = inferred
    unit = schema_unit(node)
    if unit:
        description = node.get("description", "")
        marker = f"[{unit}]"
        if marker not in description:
            node["description"] = f"{description} {marker}".strip()
    return node


def annotate_tree(node: Any) -> Any:
    """:func:`annotate_units` for every named value inside a schema, in place.

    Walks object properties, list items and alternatives, so that numbers
    nested in structured parameters and results carry their units too.
    """
    if not isinstance(node, dict):
        return node
    properties = node.get("properties")
    if isinstance(properties, dict):
        for name, sub in properties.items():
            if isinstance(sub, dict):
                annotate_units(name, sub)
                annotate_tree(sub)
    for key in ("items", "additionalProperties"):
        annotate_tree(node.get(key))
    patterns = node.get("patternProperties")
    if isinstance(patterns, dict):
        for sub in patterns.values():
            annotate_tree(sub)
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in node.get(key, ()):
            annotate_tree(branch)
    return node


def numbers_without_unit(node: Any, path: str = "") -> list[str]:
    """Paths of the numeric values in a schema that say nothing about their unit.

    A number is accounted for when it, or a list or map it sits in, has an
    ``x-unit`` (which may be ``"1"`` for counts, indices and ratios).
    """
    if not isinstance(node, dict) or "x-unit" in node:
        return []
    out: list[str] = []
    kind = node.get("type")
    numeric = kind in _NUMERIC or (isinstance(kind, list) and any(k in _NUMERIC for k in kind))
    if numeric and "enum" not in node and "const" not in node:
        out.append(path or "value")
    properties = node.get("properties")
    if isinstance(properties, dict):
        for name, sub in properties.items():
            out += numbers_without_unit(sub, f"{path}.{name}" if path else name)
    out += numbers_without_unit(node.get("items"), f"{path}[]")
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        out += numbers_without_unit(extra, f"{path}{{}}")
    patterns = node.get("patternProperties")
    if isinstance(patterns, dict):
        for sub in patterns.values():
            out += numbers_without_unit(sub, f"{path}{{}}")
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in node.get(key, ()):
            out += numbers_without_unit(branch, path)
    return out


# --------------------------------------------------------------------------
# limits


def narrow_params(
    schema: Mapping[str, Any],
    limits: Mapping[str, Mapping[str, Any]],
    *,
    where: str,
    allows: str = "the capability allows",
    strict: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Tighten a parameter schema with per-parameter limits.

    ``limits`` maps parameter names to ``{"min": ..., "max": ..., "allowed": [...]}``.
    Limits can only make a schema stricter.  Raises :class:`ConfigurationError`
    for unknown parameters, malformed limits, and limits that leave no valid
    value.  A ``min`` or ``max`` looser than what the schema already demands
    is, with ``strict``, a :class:`ConfigurationError` that states both bounds
    (``allows`` names who set the existing one); without it the stricter
    bound is kept and the looser one is reported in the returned warnings.
    :meth:`labmux.device.Device.apply_overrides` - the way every limit reaches
    a device - is strict; the lenient form is for tools that report every
    problem of a file at once.

    A default that the narrowed parameter no longer accepts is removed and the
    parameter becomes required: a limit must never be bypassed by leaving the
    parameter out, and the published schema must not contradict itself.  (A
    default of ``null`` on an optional parameter - "not set" - stays.)

    Returns the narrowed schema and the warnings.
    """
    out = copy.deepcopy(dict(schema))
    warnings: list[str] = []
    props: dict[str, Any] = out.get("properties", {})
    for param, limit in limits.items():
        if param not in props:
            raise ConfigurationError(
                f"{where}: limit refers to unknown parameter {param!r}",
                hint=f"parameters are: {', '.join(sorted(props)) or '(none)'}",
            )
        if not isinstance(limit, Mapping) or not limit or set(limit) - _LIMIT_KEYS:
            raise ConfigurationError(
                f"{where}: limit for {param!r} must be a mapping with min / max / allowed",
            )
        node = props[param]
        if "allowed" in limit:
            _narrow_allowed(node, limit["allowed"], where=f"{where}.{param}")
        if "min" in limit or "max" in limit:
            branches = _numeric_branches(node)
            if not branches:
                raise ConfigurationError(f"{where}: {param!r} is not numeric; min / max do not apply")
            for branch in branches:
                warnings += _narrow_range(
                    branch, limit, where=f"{where}.{param}", allows=allows, strict=strict
                )
        if "default" in node and not Draft202012Validator(node).is_valid(node["default"]):
            del node["default"]
            if param not in out.get("required", ()):
                out["required"] = [*out.get("required", ()), param]
    return out, warnings


def remove_params(schema: Mapping[str, Any], names: Iterable[str], *, where: str) -> dict[str, Any]:
    """Drop optional parameters from a parameter schema.

    For a device that does not offer an optional parameter of a capability's
    command: the parameter disappears from the published schema, so passing
    it is refused like any unknown parameter.
    """
    out = copy.deepcopy(dict(schema))
    props: dict[str, Any] = out.get("properties", {})
    required = set(out.get("required", ()))
    for name in names:
        if name not in props:
            raise ConfigurationError(
                f"{where}: cannot remove unknown parameter {name!r}",
                hint=f"parameters are: {', '.join(sorted(props)) or '(none)'}",
            )
        if name in required:
            raise ConfigurationError(f"{where}: {name!r} is a required parameter and cannot be removed")
        del props[name]
    return out


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _narrow_range(
    branch: dict[str, Any], limit: Mapping[str, Any], *, where: str, allows: str, strict: bool
) -> list[str]:
    warnings: list[str] = []
    for key, keyword, exclusive, lower in (
        ("min", "minimum", "exclusiveMinimum", True),
        ("max", "maximum", "exclusiveMaximum", False),
    ):
        if key not in limit:
            continue
        value = limit[key]
        if not _is_number(value):
            raise ConfigurationError(f"{where}: {key} must be a number, got {value!r}")
        closed, open_ = branch.get(keyword), branch.get(exclusive)
        # Wider than a bound in force: below an inclusive minimum, or beyond an
        # exclusive one (``min: 0`` on a parameter that must be above 0 changes
        # nothing and is accepted).
        kept: tuple[str, Any] | None = None
        if closed is not None and (value < closed if lower else value > closed):
            existing, kept = f"{key} {closed:g}", (keyword, closed)
        elif open_ is not None and (value < open_ if lower else value > open_):
            existing, kept = f"{'above' if lower else 'below'} {open_:g}", (exclusive, open_)
        else:
            existing = ""
        if existing and strict:
            raise ConfigurationError(
                f"{where}: {key} {value:g} is wider than {allows} ({existing}); "
                "a limit can only narrow a range: narrow it or delete it",
                hint="Limits make an instrument stricter than its capability, never more permissive.",
            )
        if kept is not None:
            warnings.append(
                f"{where}: {key}={value} is looser than the built-in {kept[0]} {kept[1]}; keeping {kept[1]}"
            )
            continue
        branch[keyword] = value
    low = branch.get("minimum", branch.get("exclusiveMinimum"))
    high = branch.get("maximum", branch.get("exclusiveMaximum"))
    if low is not None and high is not None and low > high:
        raise ConfigurationError(f"{where}: limits leave no valid value (min {low} > max {high})")
    return warnings


def _narrow_allowed(node: dict[str, Any], allowed: Any, *, where: str) -> None:
    if not isinstance(allowed, list) or not allowed:
        raise ConfigurationError(f"{where}: allowed must be a non-empty list")
    for branch in (node, *(b for b in node.get("anyOf", ()) if isinstance(b, dict))):
        # For a list parameter, "allowed" names the values its elements may take.
        if isinstance(branch.get("items"), dict):
            node = branch["items"]
            break
    validator = Draft202012Validator(node)
    bad = [value for value in allowed if not validator.is_valid(value)]
    if bad:
        raise ConfigurationError(
            f"{where}: allowed values {bad!r} are not valid for this parameter in the first place"
        )
    branches = [b for b in node.get("anyOf", ()) if isinstance(b, dict)]
    if any(b.get("type") == "null" for b in branches) and None not in allowed:
        # An optional parameter stays optional: its values are narrowed, "no value" is not taken
        # away (leaving the parameter out resolves to null as well).
        for branch in branches:
            if branch.get("type") != "null":
                inner = Draft202012Validator(branch)
                branch["enum"] = [value for value in allowed if inner.is_valid(value)]
        return
    # ``enum`` alongside the existing keywords means "both must hold".
    node["enum"] = list(allowed)


# --------------------------------------------------------------------------
# validation


def _non_finite(value: Any, path: tuple[Any, ...] = ()) -> Iterable[tuple[tuple[Any, ...], float]]:
    if len(path) > _MAX_DEPTH:  # callers refuse such data first (see SchemaValidator.violations)
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _non_finite(item, (*path, key))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _non_finite(item, (*path, index))


#: How much of a caller's value an error message quotes.
_EXCERPT_CHARS = 80
#: How many violations an error lists in its details (the count says how many there were).
_MAX_LISTED = 50


def value_excerpt(value: Any, limit: int = _EXCERPT_CHARS) -> str:
    """A caller's value as an error message may quote it: its ``repr``, cut to an excerpt with the length.

    Every message about invalid parameters quotes values through this, so
    that a 100 kB argument does not make a 100 kB error - which would go to
    the model, to the audit log and to an operator's screen.
    """
    try:
        text = repr(value)
    except Exception:  # RecursionError, a repr that raises: say what it is instead
        return f"<{type(value).__name__}>"
    if len(text) <= limit:
        return text
    if isinstance(value, (str, bytes)):
        size = f"{len(value)} characters" if isinstance(value, str) else f"{len(value)} bytes"
    elif isinstance(value, (list, tuple, dict)):
        size = f"{len(value)} item{'' if len(value) == 1 else 's'}, {len(text)} characters as text"
    else:
        size = f"{len(text)} characters as text"
    return f"{text[:limit]}... ({size})"


def _cut(text: str, limit: int = 2 * _EXCERPT_CHARS) -> str:
    """Text that may hold a caller's words (a parameter path, a message), bounded."""
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} characters)"


def _path_text(path: tuple[Any, ...]) -> str:
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else str(part))
    return text or "value"


def json_safe(value: Any, _depth: int = 0) -> Any:
    """Make device output strictly JSON-compatible.

    Non-finite floats (``NaN``, ``inf``) have no JSON representation and are
    replaced by ``None``: "no value" is what a failed reading means.  Data is
    followed 64 levels deep; a container below that becomes the text
    ``"(nested too deeply)"`` - an instrument's reply, or anything else that
    passes through here, cannot exhaust the stack.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (dict, list, tuple)) and _depth >= _MAX_DEPTH:
        return _TOO_DEEP
    if isinstance(value, dict):
        return {str(key): json_safe(item, _depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item, _depth + 1) for item in value]
    return value


def _too_deep(value: Any, limit: int = _MAX_DEPTH) -> bool:
    """Whether ``value`` has containers more than ``limit`` levels deep (found without recursion)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Iterable[Any] = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


class SchemaValidator:
    """Validates call parameters against one (effective) parameter schema."""

    def __init__(self, schema: Mapping[str, Any], *, where: str) -> None:
        self.schema = dict(schema)
        self.where = where
        try:
            Draft202012Validator.check_schema(self.schema)
        except SchemaError as exc:
            raise ConfigurationError(f"{where}: invalid JSON Schema: {exc.message}") from exc
        if self.schema.get("type") != "object":
            raise ConfigurationError(f"{where}: a parameter schema must have type 'object'")
        self._validator = Draft202012Validator(self.schema)

    def violations(self, params: Any) -> list[dict[str, Any]]:
        """Every way in which ``params`` breaks the schema (empty list = valid)."""
        if not isinstance(params, dict):
            return [
                {
                    "param": None,
                    "rule": "type",
                    "message": f"parameters must be an object, got {_json_excerpt(params)}",
                }
            ]
        if _too_deep(params):
            # Refused before anything walks it: the checks below recurse.
            return [
                {
                    "param": None,
                    "rule": "depth",
                    "message": f"parameters are nested more than {_MAX_DEPTH} levels deep",
                }
            ]
        out: list[dict[str, Any]] = []
        # NaN and infinities slip through "minimum" / "maximum" (every comparison
        # with NaN is false), so they are refused before the schema is consulted.
        for path, value in _non_finite(params):
            out.append(
                {
                    "param": _cut(str(path[0])) if path else None,
                    "rule": "finite",
                    "message": f"{_cut(_path_text(path))} = {value!r} is not a finite number",
                }
            )
        if out:
            return out
        errors = sorted(self._validator.iter_errors(params), key=lambda e: list(map(str, e.path)))
        for error in errors:
            out.extend(self._describe(error, params))
        return out

    def validate(self, params: Any) -> None:
        """Raise :class:`InvalidParametersError` listing every violation."""
        found = self.violations(params)
        if not found:
            return
        summary = "; ".join(v["message"] for v in found[:6])
        if len(found) > 6:
            summary += f"; and {len(found) - 6} more"
        details: dict[str, Any] = {"violations": found[:_MAX_LISTED], "schema": self._schema_for(found)}
        if len(found) > _MAX_LISTED:
            details["violations_total"] = len(found)  # bounded, like the values quoted in them
        raise InvalidParametersError(
            f"invalid parameters for {self.where}: {summary}",
            hint="Fix the listed parameters; the accepted schema is in details.schema.",
            details=details,
        )

    def _schema_for(self, found: list[dict[str, Any]]) -> dict[str, Any]:
        """The part of the schema that the violations are about.

        Only the parameters they name - and, for an unknown one, the one it
        was probably meant to be - with the schema's ``required`` list: the
        caller has the rest already (from the command's description), and an
        error that repeats a large schema costs a model more than it tells
        it.  The whole schema where a violation is about no one parameter.
        """
        props: Mapping[str, Any] = self.schema.get("properties", {})
        named: set[str] = set()
        for violation in found:
            param = violation.get("param")
            if violation.get("rule") == "unknown" and isinstance(param, str):
                param = _closest(param, list(props))
            elif param not in props:
                param = None
            if param is None:
                if violation.get("rule") != "unknown":
                    return copy.deepcopy(self.schema)
                continue
            named.add(param)
        subset = {key: value for key, value in self.schema.items() if key != "properties"}
        subset["properties"] = {name: props[name] for name in sorted(named)}
        if len(named) < len(props):
            subset["x-partial"] = "only the parameters named in the violations; describe_device has them all"
        return copy.deepcopy(subset)

    # -- error rendering ------------------------------------------------

    def _describe(
        self, error: _JsonSchemaValidationError, params: dict[str, Any]
    ) -> Iterable[dict[str, Any]]:
        props: dict[str, Any] = self.schema.get("properties", {})
        rule = str(error.validator)

        if rule == "required" and not error.path:
            required = error.validator_value if isinstance(error.validator_value, list) else []
            for name in required:
                if name not in params:
                    yield {
                        "param": name,
                        "rule": "required",
                        "message": f"missing required parameter {name!r}",
                    }
            return

        if rule == "additionalProperties" and not error.path:
            for name in sorted(set(params) - set(props)):
                guess = _closest(name, list(props))
                suggestion = f" - did you mean {guess!r}?" if guess else ""
                if guess:
                    # Renaming alone would change what the number means (5 min read as 5 s).
                    node = props.get(guess)
                    unit = schema_unit(node) if isinstance(node, Mapping) else None
                    note = conversion_note(str(name), guess, unit or unit_for_name(guess))
                    suggestion += f" ({note})" if note else ""
                yield {
                    "param": _cut(str(name)),  # a caller's word, as long as the caller made it
                    "rule": "unknown",
                    "message": f"unknown parameter {value_excerpt(name)}{suggestion}",
                }
            return

        param = str(error.path[0]) if error.path else None
        where = _cut(".".join(str(p) for p in error.path) or "parameters")
        unit = schema_unit(props.get(param, {})) if param else None
        suffix = f" {unit}" if unit else ""
        value = error.instance
        shown = _json_excerpt(value)
        bound = error.validator_value
        if rule in ("anyOf", "oneOf") and value is not None and isinstance(bound, list):
            # An optional value ({X} or null) that is given: what is wrong with it is what X
            # says - "above the maximum of 4500 rpm" - not that it matches no alternative.
            given = [b for b in bound if isinstance(b, Mapping) and b.get("type") != "null"]
            if len(given) == 1 and len(given) < len(bound):
                inner = list(type(self._validator)(given[0]).iter_errors(value))
                for sub in inner:
                    sub.path.extendleft(reversed(list(error.path)))
                    yield from self._describe(sub, params)
                if inner:
                    return
        if rule == "maximum":
            message = f"{where} = {shown} is above the maximum of {bound}{suffix}"
        elif rule == "minimum":
            message = f"{where} = {shown} is below the minimum of {bound}{suffix}"
        elif rule == "exclusiveMaximum":
            message = f"{where} = {shown} must be less than {bound}{suffix}"
        elif rule == "exclusiveMinimum":
            message = f"{where} = {shown} must be greater than {bound}{suffix}"
        elif rule == "enum":
            message = f"{where} = {shown} is not one of {bound!r}"
        elif rule == "type":
            message = f"{where} = {shown} has the wrong type; expected {_type_name(bound)}"
        else:
            # jsonschema's own words ("... is too long", "... does not match ...") quote
            # the whole value; the excerpt takes its place.
            text = error.message
            with contextlib.suppress(Exception):
                text = text.replace(repr(value), shown)
            message = f"{where}: {_cut(text, 4 * _EXCERPT_CHARS)}"
        yield {"param": None if param is None else _cut(param), "rule": rule, "message": message}


def _json_excerpt(value: Any) -> str:
    """A value that breaks the schema as a message quotes it: in JSON spelling, bounded.

    ``null``, ``true``, ``{"sample_id": 1}`` - the form a model sends and
    will copy from - for everything but text, which keeps its quotes as
    :func:`value_excerpt` gives them.
    """
    if isinstance(value, str) or not isinstance(value, (type(None), bool, int, float, list, dict)):
        return value_excerpt(value)
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return value_excerpt(value)
    if len(text) <= _EXCERPT_CHARS:
        return text
    return value_excerpt(value)


def _closest(name: str, known: list[str]) -> str | None:
    """Best guess at the parameter a caller meant (``temp`` -> ``temperature_c``)."""
    close = difflib.get_close_matches(name, known, n=1, cutoff=0.6)
    if close:
        return close[0]
    lowered = name.lower()
    related = [k for k in known if len(lowered) >= 3 and (lowered in k or k in lowered)]
    if not related:
        stem = lowered.split("_")[0]
        related = [k for k in known if len(stem) >= 3 and k.startswith(stem)]
    return related[0] if len(related) == 1 else None


def _type_name(expected: Any) -> str:
    if isinstance(expected, list):
        return " or ".join(str(e) for e in expected)
    return str(expected)


def apply_defaults(schema: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``params`` with the schema's defaults filled in, at every level.

    The result is what is shown to a human approver, written to the audit
    log and handed to the command's handler, so that nothing about a call is
    left implicit: a default inside a nested object or inside the elements of
    a list is as much part of the request as one at the top.  Parameters
    nested more than 64 levels deep raise :class:`InvalidParametersError`
    (:class:`SchemaValidator` refuses them first).
    """
    if _too_deep(params):
        raise InvalidParametersError(
            f"parameters are nested more than {_MAX_DEPTH} levels deep",
            hint="Send flatter parameters; nothing a command takes is nested that deep.",
        )
    filled = _with_defaults(schema, params)
    assert isinstance(filled, dict)
    return filled


def _with_defaults(node: Any, value: Any) -> Any:
    if not isinstance(node, Mapping):
        return copy.deepcopy(value)
    if isinstance(value, Mapping):
        branch = _object_branch(node)
        out = {key: copy.deepcopy(item) for key, item in value.items()}
        for name, sub in (branch.get("properties") or {}).items():
            if not isinstance(sub, Mapping):
                continue
            if name in out:
                out[name] = _with_defaults(sub, value[name])
            elif "default" in sub:
                # A default may itself be incomplete ({} for an object with defaults inside).
                out[name] = _with_defaults(sub, sub["default"])
        return out
    if isinstance(value, (list, tuple)):
        items = node.get("items")
        if not isinstance(items, Mapping):
            for branch in _branches(node):
                if isinstance(branch.get("items"), Mapping):
                    items = branch["items"]
                    break
        return [_with_defaults(items, item) for item in value]
    return copy.deepcopy(value)


def _branches(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [b for key in ("anyOf", "oneOf") for b in node.get(key, ()) if isinstance(b, Mapping)]


def _object_branch(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """The schema that describes an object value: ``node`` itself, or its one object alternative."""
    if isinstance(node.get("properties"), Mapping):
        return node
    described = [b for b in _branches(node) if isinstance(b.get("properties"), Mapping)]
    # With several object alternatives it is not for this function to guess which one is meant.
    return described[0] if len(described) == 1 else {}
