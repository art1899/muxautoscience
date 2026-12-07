"""Write docs/capabilities.md, the reference of the standard capabilities, from their definitions.

The capability classes in :mod:`labmux.capabilities` are the only source: their docstrings, the
JSON Schemas built from their signatures and the flags of each command.  The page is never edited
by hand - a test (``tests/test_docs.py``) compares the committed file with what this script
writes, so a change to a capability that is not followed by ``python scripts/gen_capability_docs.py``
fails the test suite.

Usage::

    python scripts/gen_capability_docs.py            # write docs/capabilities.md
    python scripts/gen_capability_docs.py --check    # exit 1 if the file is out of date
    python scripts/gen_capability_docs.py --stdout   # print the page instead

The output depends on nothing but the capability definitions: no dates, no paths, no versions of
other packages.
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = ["OUTPUT", "groups", "main", "render"]

#: Where the page goes, relative to the repository root.
OUTPUT = Path("docs") / "capabilities.md"

_ROOT = Path(__file__).resolve().parent.parent
_UNIT_MARKER = re.compile(r"\s*\[[^\]]*\]\s*$")


def groups() -> list[tuple[str, list[type]]]:
    """The standard capabilities in the groups that ``labmux.capabilities.STANDARD`` is written in.

    The group titles are the comments in that tuple's source.  A capability that sits under no
    comment lands in a group called "Other"; so the page always lists every capability, even if
    the comments go away.
    """
    import labmux.capabilities as library

    by_name = {cls.__name__: cls for cls in library.STANDARD}
    source = inspect.getsource(library)
    start = source.index("STANDARD:")
    body = source[start : source.index("\n)", start)]
    out: list[tuple[str, list[type]]] = []
    title = "Other"
    seen: set[str] = set()
    for line in body.splitlines()[1:]:
        text = line.strip()
        if text.startswith("#"):
            title = text.lstrip("#").strip()
            continue
        name = text.rstrip(",")
        if name in by_name:
            if not out or out[-1][0] != title:
                out.append((title, []))
            out[-1][1].append(by_name[name])
            seen.add(name)
    rest = [cls for cls in library.STANDARD if cls.__name__ not in seen]
    if rest:
        out.append(("Other", rest))
    return out


# --------------------------------------------------------------------------
# text helpers


def _md(text: str) -> str:
    """Docstring text as Markdown: reStructuredText literals become code spans."""
    return re.sub(r"``([^`]+)``", r"`\1`", text)


def _cell(text: str) -> str:
    """Text for one table cell: one line, pipes escaped."""
    return " ".join(_md(text).split()).replace("|", "\\|")


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def _join_lines(paragraph: str) -> str:
    """A paragraph re-flowed onto one line, unless it is a list or an indented block."""
    lines = paragraph.splitlines()
    if any(line.lstrip().startswith(("* ", "- ")) for line in lines) or any(
        line.startswith("    ") for line in lines[1:]
    ):
        return _md(paragraph)
    return _md(" ".join(paragraph.split()))


def _description(node: Mapping[str, Any]) -> str:
    """A schema node's description without the ``[unit]`` marker labmux appends to it."""
    return _UNIT_MARKER.sub("", str(node.get("description", ""))).strip()


def _number(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value)


# --------------------------------------------------------------------------
# schema words


def _branches(node: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], bool]:
    """The non-null alternatives of a node, and whether ``null`` is one of them."""
    alternatives = node.get("anyOf") or node.get("oneOf")
    if not isinstance(alternatives, list):
        return [node], False
    branches = [b for b in alternatives if isinstance(b, Mapping) and b.get("type") != "null"]
    nullable = any(isinstance(b, Mapping) and b.get("type") == "null" for b in alternatives)
    return branches, nullable


def _type_words(node: Mapping[str, Any]) -> str:
    branches, nullable = _branches(node)
    words: list[str] = []
    for branch in branches:
        kind = branch.get("type")
        if "enum" in branch:
            words.append("one of " + ", ".join(f"`{json.dumps(v)}`" for v in branch["enum"]))
        elif "const" in branch:
            words.append(f"`{json.dumps(branch['const'])}`")
        elif kind == "array":
            items = branch.get("items")
            inner = _type_words(items) if isinstance(items, Mapping) else "value"
            words.append(f"list of {inner}")
        elif kind == "object" and not branch.get("properties"):
            extra = branch.get("additionalProperties") or next(
                iter((branch.get("patternProperties") or {}).values()), None
            )
            words.append(f"map of {_type_words(extra)}" if isinstance(extra, Mapping) else "object")
        else:
            words.append(str(kind or "value"))
    text = " or ".join(words) or "value"
    return f"{text} or null" if nullable else text


def _bounds(node: Mapping[str, Any]) -> str:
    low, high = node.get("minimum"), node.get("maximum")
    low_open, high_open = node.get("exclusiveMinimum"), node.get("exclusiveMaximum")
    left = f"above {_number(low_open)}" if low_open is not None else (_number(low) if low is not None else "")
    right = (
        f"below {_number(high_open)}"
        if high_open is not None
        else (_number(high) if high is not None else "")
    )
    if left and right:
        return f"{left} to {right}"
    if left:
        return left if low_open is not None else f"at least {left}"
    if right:
        return right if high_open is not None else f"at most {right}"
    return ""


def _range_words(node: Mapping[str, Any]) -> str:
    """What values a node accepts beyond its type: bounds, lengths, patterns."""
    parts: list[str] = []
    branches, _ = _branches(node)
    for branch in branches:
        bounds = _bounds(branch)
        if bounds:
            parts.append(bounds)
        if "minItems" in branch or "maxItems" in branch:
            low, high = branch.get("minItems"), branch.get("maxItems")
            if low is not None and high is not None:
                parts.append(f"{low} to {high} items")
            elif low is not None:
                parts.append(f"at least {low} items")
            else:
                parts.append(f"at most {high} items")
        if "minLength" in branch or "maxLength" in branch:
            low, high = branch.get("minLength"), branch.get("maxLength")
            if low is not None and high is not None:
                parts.append(f"{low} to {high} characters")
            elif low is not None:
                parts.append(f"at least {low} characters")
            else:
                parts.append(f"at most {high} characters")
        if "pattern" in branch:
            parts.append(f"matches `{branch['pattern']}`")
        items = branch.get("items")
        if isinstance(items, Mapping) and not items.get("properties"):
            inner = _range_words(items)
            if inner:
                parts.append(f"each {inner}")
        patterns = branch.get("patternProperties")
        if isinstance(patterns, Mapping):
            for key in patterns:
                parts.append(f"keys match `{key}`")
    return "; ".join(parts)


def _unit(node: Mapping[str, Any]) -> str:
    unit = node.get("x-unit")
    if isinstance(unit, str) and unit and unit != "1":
        return unit
    if unit == "1":
        return "(none)"
    return ""


def _fields(schema: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, Mapping[str, Any], bool]]:
    """``(dotted name, node, required)`` for every named field, nested ones after their parent."""
    branches, _ = _branches(schema)
    for branch in branches:
        required = set(branch.get("required") or ())
        for name, node in (branch.get("properties") or {}).items():
            if not isinstance(node, Mapping):
                continue
            path = f"{prefix}{name}"
            yield path, node, name in required
            for sub_branch in _branches(node)[0]:
                items = sub_branch.get("items")
                if isinstance(items, Mapping) and items.get("properties"):
                    yield from _fields(items, f"{path}[].")
                elif sub_branch.get("properties"):
                    yield from _fields(sub_branch, f"{path}.")


# --------------------------------------------------------------------------
# the page


def _param_table(params: Mapping[str, Any]) -> list[str]:
    rows = list(_fields(params))
    if not rows:
        return ["No parameters.", ""]
    out = [
        "| parameter | type | unit | allowed values | default | description |",
        "|---|---|---|---|---|---|",
    ]
    for name, node, required in rows:
        if required:
            default = "required"
        elif "default" in node:
            default = "`null` (not set)" if node["default"] is None else f"`{json.dumps(node['default'])}`"
        else:
            default = "optional"
        out.append(
            f"| `{name}` | {_cell(_type_words(node))} | {_cell(_unit(node))} | "
            f"{_cell(_range_words(node))} | {_cell(default)} | {_cell(_description(node))} |"
        )
    out.append("")
    return out


def _result_table(result: Mapping[str, Any]) -> list[str]:
    rows = list(_fields(result))
    if not rows:
        words = _type_words(result)
        unit = _unit(result)
        return [f"Result: {words}{f' [{unit}]' if unit else ''}. {_md(_description(result))}".rstrip(), ""]
    out = [
        "Result (a driver may add fields of its own):",
        "",
        "| field | type | unit | always present | description |",
        "|---|---|---|---|---|",
    ]
    for name, node, required in rows:
        out.append(
            f"| `{name}` | {_cell(_type_words(node))} | {_cell(_unit(node))} | "
            f"{'yes' if required else 'no'} | {_cell(_description(node))} |"
        )
    out.append("")
    return out


def _flags(command: Mapping[str, Any], required: bool) -> str:
    words = [f"risk **{command['risk']}**"]
    words.append("required" if required else "optional")
    for key, label in (
        ("stop", "stop command"),
        ("read_only", "read-only"),
        ("long_running", "long-running"),
        ("cancellable", "cancellable"),
        ("idempotent", "idempotent"),
        ("allowed_while_busy", "allowed while busy"),
        ("always_confirm", "always confirmed"),
        ("opt_in", "opt-in"),
    ):
        if command.get(key):
            words.append(label)
    if command.get("timeout_s") is not None:
        words.append(f"time limit {_number(command['timeout_s'])} s")
    return ", ".join(words)


def _constraint_words(constraint: Mapping[str, Any]) -> str:
    ((kind, names),) = constraint.items()
    listed = ", ".join(f"`{n}`" for n in names)
    return {
        "exactly_one_of": f"give exactly one of {listed}",
        "at_most_one_of": f"give at most one of {listed}",
        "at_least_one_of": f"give at least one of {listed}",
    }.get(kind, f"{kind}: {listed}")


def _escalation_words(escalation: Mapping[str, Any]) -> str:
    if "above" in escalation:
        when = f"above {_number(escalation['above'])}"
    elif "below" in escalation:
        when = f"below {_number(escalation['below'])}"
    else:
        when = f"equal to `{json.dumps(escalation['equals'])}`"
    reason = f" - {_md(escalation['reason'])}" if escalation.get("reason") else ""
    return f"`{escalation['param']}` {when}: risk rises to **{escalation['risk']}**{reason}"


def _command_section(name: str, command: Mapping[str, Any], required: bool) -> list[str]:
    out = [f"### {name}", "", _flags(command, required) + ".", ""]
    for paragraph in _paragraphs(str(command["description"])):
        out += [_join_lines(paragraph), ""]
    out += _param_table(command["params"])
    for constraint in command.get("constraints", ()):
        out += [f"Rule: {_constraint_words(constraint)}.", ""]
    escalations = command.get("escalations", ())
    if escalations:
        out += ["Escalations:", ""]
        out += [f"* {_escalation_words(e)}" for e in escalations]
        out.append("")
    checks = command.get("checks", ())
    if checks:
        out += ["Operator checks (shown to the person who approves):", ""]
        out += [f"* {_md(check)}" for check in checks]
        out.append("")
    if command.get("result") is None:
        out += ["Result: nothing.", ""]
    else:
        out += _result_table(command["result"])
    return out


def _property_table(properties: Mapping[str, Mapping[str, Any]], required: set[str]) -> list[str]:
    if not properties:
        return []
    out = [
        "Properties:",
        "",
        "| property | type | unit | required | description |",
        "|---|---|---|---|---|",
    ]
    for name, prop in properties.items():
        schema = prop.get("schema", {})
        out.append(
            f"| `{name}` | {_cell(_type_words(schema))} | {_cell(_unit(schema))} | "
            f"{'yes' if name in required else 'no'} | {_cell(str(prop.get('description', '')))} |"
        )
    out.append("")
    nested = [
        (f"{name}.{field}", node, req)
        for name, prop in properties.items()
        for field, node, req in _fields(prop.get("schema", {}))
    ]
    if nested:
        out += [
            "Fields of structured properties:",
            "",
            "| field | type | unit | always present | description |",
            "|---|---|---|---|---|",
        ]
        for name, node, req in nested:
            out.append(
                f"| `{name}` | {_cell(_type_words(node))} | {_cell(_unit(node))} | "
                f"{'yes' if req else 'no'} | {_cell(_description(node))} |"
            )
        out.append("")
    return out


def _capability_section(spec: Mapping[str, Any]) -> list[str]:
    required = set(spec["required"])
    out = [f"## {spec['id']}", ""]
    line = f"**{spec['title']}**, version {spec['version']}."
    if spec["extends"]:
        line += (
            " Extends "
            + ", ".join(f"[{e}](#{e})" for e in spec["extends"])
            + (": a device that offers this capability offers that one too.")
        )
    out += [line, ""]
    authors: list[str] = []
    for paragraph in _paragraphs(str(spec["description"])):
        if paragraph.startswith("Driver authors:"):
            text = paragraph[len("Driver authors:") :].strip()
            authors.append(text[:1].upper() + text[1:])
        else:
            out += [_join_lines(paragraph), ""]
    commands = spec["commands"]
    properties = spec["properties"]
    summary = []
    if commands:
        summary.append("commands " + ", ".join(f"[`{n}`](#{n})" for n in commands))
    if properties:
        summary.append("properties " + ", ".join(f"`{n}`" for n in properties))
    out += ["Members: " + "; ".join(summary) + ".", ""]
    for name, command in commands.items():
        out += _command_section(name, command, name in required)
    out += _property_table(properties, required)
    if authors:
        out += ["Notes for driver authors:", ""]
        out += [_join_lines(text) for text in authors]
        out.append("")
    return out


def _first_sentence(text: str) -> str:
    first = _paragraphs(text)[0] if text.strip() else ""
    first = " ".join(first.split())
    match = re.match(r"(.+?\.)(\s|$)", first)
    return _md(match.group(1) if match else first)


def render() -> str:
    """The complete page, as it should be on disk."""
    from labmux.capability import capability_spec
    from labmux.model import SPEC_VERSION

    grouped = [(title, [capability_spec(cls).to_dict() for cls in classes]) for title, classes in groups()]
    count = sum(len(specs) for _, specs in grouped)
    out = [
        "<!-- Generated by scripts/gen_capability_docs.py from the capability definitions. Do not edit:",
        "     change the capability, then run `python scripts/gen_capability_docs.py`. -->",
        "",
        "# The standard capabilities",
        "",
        f"labmux ships {count} capabilities (descriptor format `SPEC_VERSION` {SPEC_VERSION}). A capability is a "
        "set of commands and properties that means the same on every instrument that offers it; "
        "[concepts.md](concepts.md) explains the terms and [specification.md](specification.md) the "
        "rules behind them. This page is generated from the definitions in `labmux.capabilities`; "
        "`labmux spec CAPABILITY` prints the same for one capability in the terminal, and "
        "`labmux spec --out DIR` writes it as JSON.",
        "",
        "How to read a command:",
        "",
        "* **risk** is the worst plausible outcome of a mistaken call (`safe`, `low`, `moderate`, "
        "`high`). Which levels wait for a person is the lab's policy "
        "([configuration.md](configuration.md#the-safety-policy)).",
        "* **required** commands and properties are what a device must implement to claim the "
        "capability; **optional** ones it may leave out.",
        "* **allowed values** are the capability's outer bounds. A driver narrows them to what its "
        "instrument can do, and a site narrows them further with `limits`; `describe_device` and "
        "`labmux describe` show the narrowed ranges of a configured device.",
        "* A **stop command** is never held back: no approval, no deny rule, no rate limit, no "
        "interlock, not even an emergency stop.",
        "* **long-running** commands return a job to follow; **cancellable** ones can be "
        "interrupted by cancelling that job.",
        "* An **escalation** raises the risk of one call when a parameter crosses a threshold. "
        "**Operator checks** are shown to the person who approves, because software cannot see them.",
        "",
        "## Contents",
        "",
    ]
    for title, specs in grouped:
        out += [f"**{title}**", ""]
        out += [f"* [{s['id']}](#{s['id']}): {_cell(_first_sentence(s['description']))}" for s in specs]
        out.append("")
    for _title, specs in grouped:
        for spec in specs:
            out += _capability_section(spec)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write docs/capabilities.md from the capability definitions."
    )
    parser.add_argument("--check", action="store_true", help="exit 1 if the file differs from the output")
    parser.add_argument("--stdout", action="store_true", help="print the page instead of writing it")
    ns = parser.parse_args(argv)
    page = render()
    target = _ROOT / OUTPUT
    if ns.stdout:
        sys.stdout.write(page)
        return 0
    if ns.check:
        current = target.read_text(encoding="utf-8") if target.is_file() else ""
        if current != page:
            print(f"{OUTPUT} is out of date: run python scripts/gen_capability_docs.py", file=sys.stderr)
            return 1
        print(f"{OUTPUT} is up to date.")
        return 0
    target.write_text(page, encoding="utf-8")
    print(f"Wrote {OUTPUT} ({len(page.splitlines())} lines).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
