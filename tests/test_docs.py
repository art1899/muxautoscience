"""The documentation checks. Conventions every Markdown file in this repository follows:

1. Relative links resolve: the file or directory exists, and a #anchor names a heading of the target page
   (GitHub's heading slugs) or an <a id="..."> in it. External links are not fetched.
2. A fenced ```yaml block whose first line is "# lab.yaml" is a complete lab configuration: it loads with
   load_config and builds with build_lab(simulate=True) on its own (no files next to it, ${VAR:-default}).
3. docs/capabilities.md is generated: change a capability, then run python scripts/gen_capability_docs.py.
4. Commands are in ```bash blocks (or inline code starting with "labmux "); every "labmux SUBCOMMAND" there
   exists, with its --options and, where it takes one, a valid action word (labmux estop reset).
5. No file contains TODO, TBD, XXX, a github.com/labmux link or a literal token-looking string (a hash is not
   a token: hex digests and the subresource-integrity hashes of a package-lock.json pass).
6. Packaging: the source distribution ships every file that its tests and its documents need, and tests
   marked ``hardware`` do not run unless they are asked for.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from labmux.cli import build_parser
from labmux.config import build_lab, load_config

ROOT = Path(__file__).resolve().parent.parent

#: Directories that are not documentation (tools' caches, the virtualenv, build output).
_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "__pycache__",
    "node_modules",
    "build",
    "dist",
}


def _git_ignored_dirs() -> frozenset[str]:
    """The directories of this checkout that git ignores as a whole, relative to the repository with a
    trailing ``/`` (``examples/browser/site/``, ``examples/browser/runtime/``, ...): built or downloaded,
    never committed.  None outside a git checkout: a source distribution holds no such directory.
    """
    if not (ROOT / ".git").exists():
        return frozenset()
    try:
        done = subprocess.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if done.returncode != 0:
        return frozenset()
    return frozenset(name for name in done.stdout.split("\0") if name.endswith("/"))


_GIT_IGNORED_DIRS = _git_ignored_dirs()


def _skipped_dir(directory: Path) -> bool:
    """Not documentation: a hidden directory (a contributor's ``.venv-311``, tools' caches), a
    virtual environment whatever its name (it has a ``pyvenv.cfg``), build output, and in a git
    checkout any directory that git ignores (the browser demonstration's built sites and downloads).

    ``.github`` is the one hidden directory with documents of the repository's own (the pull request
    template); it is checked.
    """
    name = directory.name
    return (
        (name.startswith(".") and name != ".github")
        or name in _SKIP_DIRS
        or name.endswith(".egg-info")
        or (directory / "pyvenv.cfg").is_file()
        or (
            directory.is_relative_to(ROOT)
            and directory.relative_to(ROOT).as_posix() + "/" in _GIT_IGNORED_DIRS
        )
    )


def _files_under(top: Path) -> list[Path]:
    """Every file under ``top``, without descending into the directories of :func:`_skipped_dir`."""
    found: list[Path] = []
    for here, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if not _skipped_dir(Path(here) / d)]
        found.extend(Path(here) / f for f in files)
    return sorted(found)


def _markdown_files() -> list[Path]:
    return [path for path in _files_under(ROOT) if path.suffix == ".md"]


MARKDOWN = _markdown_files()


def _ids(paths: list[Path]) -> list[str]:
    return [str(p.relative_to(ROOT)) for p in paths]


# --------------------------------------------------------------------------
# reading Markdown


_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})\s*([^\s`]*)[^`]*$")


def _blocks(text: str) -> Iterator[tuple[str, list[str], int]]:
    """``(info string, lines, first line number)`` for every fenced code block."""
    lines = text.splitlines()
    n = 0
    while n < len(lines):
        match = _FENCE.match(lines[n])
        if not match:
            n += 1
            continue
        fence, info, start = match.group(2), match.group(3).lower(), n + 1
        body: list[str] = []
        n += 1
        while n < len(lines) and not (
            lines[n].strip().startswith(fence[0] * len(fence)) and set(lines[n].strip()) <= {fence[0]}
        ):
            body.append(lines[n])
            n += 1
        n += 1
        yield info, body, start + 1


def _prose(text: str) -> list[tuple[int, str]]:
    """``(line number, line)`` of every line outside fenced code blocks, inline code removed."""
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    n = 0
    while n < len(lines):
        match = _FENCE.match(lines[n])
        if match:
            fence = match.group(2)
            n += 1
            while n < len(lines) and not (
                lines[n].strip().startswith(fence[0] * len(fence)) and set(lines[n].strip()) <= {fence[0]}
            ):
                n += 1
            n += 1
            continue
        out.append((n + 1, re.sub(r"(`+)(?:(?!\1).)+\1", "", lines[n])))
        n += 1
    return out


def _inline_code(text: str) -> Iterator[tuple[int, str]]:
    lines = text.splitlines()
    inside: set[int] = set()
    n = 0
    while n < len(lines):
        match = _FENCE.match(lines[n])
        if match:
            fence = match.group(2)
            start = n
            n += 1
            while n < len(lines) and not (
                lines[n].strip().startswith(fence[0] * len(fence)) and set(lines[n].strip()) <= {fence[0]}
            ):
                n += 1
            inside.update(range(start, n + 1))
        n += 1
    for number, line in enumerate(lines):
        if number in inside:
            continue
        for match in re.finditer(r"(`+)((?:(?!\1).)+)\1", line):
            yield number + 1, match.group(2).strip()


def _strip_markup(heading: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # links and images: their text
    text = re.sub(r"<[^>]+>", "", text)  # inline HTML
    text = text.replace("`", "")
    text = re.sub(r"(\*\*|__|\*)", "", text)
    return text.strip()


def _slug(heading: str) -> str:
    """The anchor GitHub gives a heading (lower case, punctuation dropped, spaces to hyphens)."""
    text = _strip_markup(heading).lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    """Every anchor a page offers: heading slugs (with -1, -2 for repeats) and explicit ids."""
    text = path.read_text(encoding="utf-8")
    found: set[str] = set()
    counts: dict[str, int] = {}
    for _number, line in _headings(text):
        base = _slug(line)
        seen = counts.get(base, 0)
        found.add(base if seen == 0 else f"{base}-{seen}")
        counts[base] = seen + 1
    found.update(re.findall(r"<a\s+(?:id|name)=\"([^\"]+)\"", text))
    return found


def _headings(text: str) -> Iterator[tuple[int, str]]:
    lines = text.splitlines()
    n = 0
    while n < len(lines):
        match = _FENCE.match(lines[n])
        if match:
            fence = match.group(2)
            n += 1
            while n < len(lines) and not (
                lines[n].strip().startswith(fence[0] * len(fence)) and set(lines[n].strip()) <= {fence[0]}
            ):
                n += 1
            n += 1
            continue
        heading = re.match(r"^ {0,3}#{1,6}\s+(.*?)\s*#*\s*$", lines[n])
        if heading:
            yield n + 1, heading.group(1)
        n += 1


_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+\"[^\"]*\")?\s*$")


def links(path: Path) -> list[tuple[int, str]]:
    """``(line number, target)`` of every link and image outside code."""
    out: list[tuple[int, str]] = []
    for number, line in _prose(path.read_text(encoding="utf-8")):
        out += [(number, m.group(1)) for m in _LINK.finditer(line)]
        reference = _REFERENCE.match(line)
        if reference:
            out.append((number, reference.group(1)))
    return out


# --------------------------------------------------------------------------
# 1. links


@pytest.mark.parametrize("page", MARKDOWN, ids=_ids(MARKDOWN))
def test_every_relative_link_resolves(page: Path) -> None:
    problems = []
    for number, target in links(page):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):  # http:, https:, mailto:
            continue
        file_part, _, anchor = target.partition("#")
        destination = (page.parent / file_part).resolve() if file_part else page
        if not destination.exists():
            problems.append(f"line {number}: {target}: there is no {destination.relative_to(ROOT.parent)}")
            continue
        if (
            anchor
            and destination.suffix == ".md"
            and destination.is_file()
            and anchor not in anchors(destination)
        ):
            problems.append(f"line {number}: {target}: {destination.name} has no heading #{anchor}")
    assert not problems, f"{page.relative_to(ROOT)}:\n  " + "\n  ".join(problems)


def test_the_slugs_follow_github() -> None:
    assert _slug("The safety policy") == "the-safety-policy"
    assert _slug("`safety:` - the policy") == "safety---the-policy"
    assert _slug("What `labmux check` verifies") == "what-labmux-check-verifies"
    assert _slug("Units, names and `x-unit`") == "units-names-and-x-unit"
    assert _slug("absorbance_reading") == "absorbance_reading"
    assert _slug("1. A [link](x.md) and **bold**") == "1-a-link-and-bold"


# --------------------------------------------------------------------------
# 2. lab configurations


def _lab_blocks() -> list[tuple[Path, int, str]]:
    out = []
    for page in MARKDOWN:
        for info, body, start in _blocks(page.read_text(encoding="utf-8")):
            if info in ("yaml", "yml") and body and body[0].strip() == "# lab.yaml":
                out.append((page, start, "\n".join(body) + "\n"))
    return out


LAB_BLOCKS = _lab_blocks()


@pytest.mark.parametrize(
    ("page", "line", "text"),
    LAB_BLOCKS,
    ids=[f"{p.relative_to(ROOT)}:{n}" for p, n, _ in LAB_BLOCKS],
)
def test_every_lab_yaml_block_builds(page: Path, line: int, text: str, tmp_path: Path) -> None:
    config_file = tmp_path / "lab.yaml"
    config_file.write_text(text, encoding="utf-8")
    load_config(config_file)
    lab = build_lab(config_file, simulate=True)
    assert lab.devices or "devices" not in text, f"{page.relative_to(ROOT)}:{line}: no device was built"


def test_there_are_lab_yaml_blocks_to_check() -> None:
    # The convention is only worth something if pages use it.
    assert len(LAB_BLOCKS) >= 10


# --------------------------------------------------------------------------
# 3. the generated capability reference


def _generator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "gen_capability_docs", ROOT / "scripts" / "gen_capability_docs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_capability_reference_is_up_to_date() -> None:
    generator = _generator()
    committed = (ROOT / "docs" / "capabilities.md").read_text(encoding="utf-8")
    assert committed == generator.render(), (
        "docs/capabilities.md differs from the capability definitions: run python scripts/gen_capability_docs.py"
    )


def test_the_capability_reference_covers_every_standard_capability() -> None:
    from labmux.capabilities import STANDARD
    from labmux.capability import capability_spec

    page = ROOT / "docs" / "capabilities.md"
    offered = anchors(page)
    for cap in STANDARD:
        cap_cls: type = cap  # capability_spec is cached; mypy cannot see that a class is hashable
        spec = capability_spec(cap_cls)
        assert spec.id in offered
        for name in spec.commands:
            assert name in offered, f"{spec.id}.{name} has no section"


def test_the_generator_is_deterministic() -> None:
    generator = _generator()
    assert generator.render() == generator.render()


def test_the_specification_lists_every_unit_suffix_and_error_code() -> None:
    import inspect

    import labmux.errors
    from labmux.units import UNIT_SUFFIXES

    text = (ROOT / "docs" / "specification.md").read_text(encoding="utf-8")
    for suffix, unit in UNIT_SUFFIXES.items():
        assert f"| `{suffix}` | `{unit}` |" in text, f"the unit table lacks {suffix}"
    codes = {
        cls.code
        for _, cls in inspect.getmembers(labmux.errors, inspect.isclass)
        if issubclass(cls, labmux.errors.LabmuxError)
    }
    for code in sorted(codes | {"internal_error"}):
        assert f"| `{code}` |" in text, f"the error table lacks {code}"


def test_the_configuration_page_lists_every_key() -> None:
    from labmux.config import AuditConfig, DeviceConfig, LabConfig
    from labmux.safety.policy import SafetyPolicy

    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    for model in (LabConfig, DeviceConfig, SafetyPolicy, AuditConfig):
        for name in model.model_fields:
            assert f"| `{name}` |" in text, f"configuration.md has no row for {model.__name__}.{name}"


# --------------------------------------------------------------------------
# 4. commands


_SHELLS = {"bash", "sh", "shell", "console", "zsh"}
_LAUNCHER = re.compile(r"^(?:\S*/)?(?:labmux|python3?\s+-m\s+labmux)(?:\s+|$)")


def _command_lines(page: Path) -> list[tuple[int, str]]:
    """``(line number, words after 'labmux')`` for every labmux command the page shows."""
    text = page.read_text(encoding="utf-8")
    out: list[tuple[int, str]] = []
    for info, body, start in _blocks(text):
        if info not in _SHELLS:
            continue
        joined: list[tuple[int, str]] = []
        for offset, line in enumerate(body):
            if joined and joined[-1][1].endswith("\\"):
                joined[-1] = (joined[-1][0], joined[-1][1][:-1].rstrip() + " " + line.strip())
            else:
                joined.append((start + offset, line.strip()))
        for number, line in joined:
            if line.startswith("#"):
                continue
            line = re.split(r"\s#\s", line)[0]
            for segment in re.split(r"&&|\|\||;|\||\$\(", line):
                words = segment.strip()
                words = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S*\s+)+", "", words)  # VAR=value prefixes
                match = _LAUNCHER.match(words)
                if match:
                    out.append((number, words[match.end() :]))
    for number, code in _inline_code(text):
        match = _LAUNCHER.match(code)
        if match and code.startswith(("labmux ", ".venv/bin/labmux ", "python -m labmux ")):
            out.append((number, code[match.end() :]))
    return out


def _subcommands() -> dict[str, argparse.ArgumentParser]:
    parser = build_parser()
    for action in parser._actions:  # argparse offers no public way to list subparsers
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("labmux has no subcommands")


SUBCOMMANDS = _subcommands()
GLOBAL_OPTIONS = {"--help", "-h", "--version", "--debug"}


def _problems(rest: str) -> list[str]:
    try:
        words = shlex.split(rest)
    except ValueError:
        words = rest.split()
    if not words or words[0].startswith("-"):
        unknown = [w for w in words if w.startswith("-") and w.split("=")[0] not in GLOBAL_OPTIONS]
        return [f"labmux has no option {w}" for w in unknown]
    name, args = words[0], words[1:]
    if not re.fullmatch(r"[a-z][a-z-]*", name):
        return []  # a placeholder such as <command> or COMMAND
    if name not in SUBCOMMANDS:
        return [f"there is no command 'labmux {name}'"]
    sub = SUBCOMMANDS[name]
    options = {s for a in sub._actions for s in a.option_strings} | GLOBAL_OPTIONS
    problems = [
        f"'labmux {name}' has no option {w.split('=')[0]}"
        for w in args
        if re.fullmatch(r"--?[a-zA-Z][\w-]*(=.*)?", w) and w.split("=")[0] not in options
    ]
    positionals = [list(a.choices) for a in sub._actions if not a.option_strings and a.choices]
    if positionals:
        plain = [w for w in args if not w.startswith("-")]
        if plain and re.fullmatch(r"[a-z]+", plain[0]) and plain[0] not in positionals[0]:
            choices = ", ".join(sorted(str(c) for c in positionals[0]))
            problems.append(f"'labmux {name} {plain[0]}': the choices are {choices}")
    return problems


@pytest.mark.parametrize("page", MARKDOWN, ids=_ids(MARKDOWN))
def test_every_labmux_command_exists(page: Path) -> None:
    problems = []
    for number, rest in _command_lines(page):
        problems += [f"line {number}: {p}: labmux {rest}" for p in _problems(rest)]
    assert not problems, f"{page.relative_to(ROOT)}:\n  " + "\n  ".join(problems)


def test_the_command_check_catches_mistakes() -> None:
    assert _problems("chek") == ["there is no command 'labmux chek'"]
    assert _problems("check --conect") == ["'labmux check' has no option --conect"]
    assert _problems("estop rest --note x") == ["'labmux estop rest': the choices are engage, reset, status"]
    assert _problems("check -c lab.yaml --driver x --connect") == []
    assert _problems("<command> --help") == []


def test_commands_are_found_in_blocks_and_inline_code(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(
        "Run `labmux check --json`, or:\n\n```bash\ncd x && labmux init demo \\\n  --force\n```\n\n"
        "```python\nfrom labmux import Lab\n```\n",
        encoding="utf-8",
    )
    assert _command_lines(page) == [(4, "init demo --force"), (1, "check --json")]


# --------------------------------------------------------------------------
# 5. placeholders and secrets


_TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".py", ".json", ".toml", ".txt", ".cfg"}
_PLACEHOLDER = re.compile(r"\b(TODO|TBD|XXX)\b|github\.com/labmux")
#: An Anthropic key, and runs of URL-safe characters (labmux's tokens: secrets.token_urlsafe(32)).
_KEY = re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")
_RUN = re.compile(r"[A-Za-z0-9_-]{20,}")
_CAMEL = re.compile(r"(?:[A-Z][a-z]+|[0-9]+)+")
#: Public, not secret: a subresource-integrity hash, as npm writes it into package-lock.json
#: ("integrity": "sha512-..."), and the address of a published claude.ai artifact (the browser demonstration's).
_PUBLIC = re.compile(
    r"\bsha(?:256|384|512)-[A-Za-z0-9+/]{40,}={0,2}|https://claude\.ai/artifact/[A-Za-z0-9]+\b"
)


def _tokens(line: str) -> list[str]:
    """Strings in ``line`` that look like a secret.

    A random token mixes upper case, lower case and digits within long stretches; identifiers
    (``hamilton_96_tiprack_300uL_filter``, ``usb-FTDI_FT232R_USB_UART_A10K2XYZ-if00-port0``,
    ``Ne1000SyringePump``) mix them only in short pieces or as capitalised words.  The hash of a
    published package (``sha512-`` and its base64 digest) and the link to a published claude.ai
    artifact are public, not secrets.
    """
    found = [m.group(0) for m in _KEY.finditer(line)]
    line = _PUBLIC.sub("", line)
    for run in _RUN.findall(line):
        for piece in re.findall(r"[A-Za-z0-9]{10,}", run):
            mixed = all(re.search(c, piece) for c in ("[A-Z]", "[a-z]", "[0-9]"))
            if mixed and not _CAMEL.fullmatch(piece):
                found.append(run)
                break
    return found


def _documentation_files() -> list[Path]:
    files = list(MARKDOWN)
    for folder in ("docs", "examples", "scripts"):
        for path in _files_under(ROOT / folder):
            if path.suffix in _TEXT_SUFFIXES and path not in files:
                files.append(path)
    return files


DOCUMENTATION = _documentation_files()


def test_hidden_directories_and_virtual_environments_are_not_read_as_documentation(tmp_path: Path) -> None:
    """A contributor's ``.venv-311`` or ``py311`` environment holds third-party pages with broken links."""
    (tmp_path / "README.md").write_text("# kept\n")
    for name in (".venv-311", ".tox", "py311"):
        (tmp_path / name / "lib").mkdir(parents=True)
        (tmp_path / name / "lib" / "README.md").write_text("[broken](nowhere.md)\n")
    (tmp_path / "py311" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text("# kept\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# kept\n")
    found = {path.relative_to(tmp_path).as_posix() for path in _files_under(tmp_path)}
    assert found == {"README.md", ".github/PULL_REQUEST_TEMPLATE.md", "docs/guide.md"}


@pytest.mark.parametrize("path", DOCUMENTATION, ids=_ids(DOCUMENTATION))
def test_no_placeholders_and_no_secrets(path: Path) -> None:
    problems = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        for match in _PLACEHOLDER.finditer(line):
            problems.append(f"line {number}: placeholder {match.group(0)!r}")
        for token in _tokens(line):
            problems.append(f"line {number}: looks like a token: {token[:12]}...")
    assert not problems, f"{path.relative_to(ROOT)}:\n  " + "\n  ".join(problems)


def test_the_token_pattern_finds_tokens_and_spares_names() -> None:
    assert _tokens("Authorization: Bearer 3Qx7_pV0kLm2NzR8wYbT5uHc1JdF9gKs4aEo6iWq-Xv")
    assert _tokens("#token=Zr4mK8pQ2xV7nB1cT9wL5yH3jD6fG0sA_eUoIiPq-Rt")
    assert _tokens("sk-ant-api03-abcdefgh")
    assert not _tokens("test_the_documented_configuration_builds_and_runs_in_simulation")
    assert not _tokens("port: /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K2XYZ-if00-port0")
    assert not _tokens("hamilton_96_tiprack_300uL_filter and Ne1000SyringePump")
    assert not _tokens("a3f0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8")  # a hash, not a credential
    integrity = "sha512-" + "Q2xhdWRlIHdyb3RlIHRoaXMgYXMgYSBzdGFuZC1pbi4K0Z9yYW5kb20vYmFzZTY0" * 2 + "Aa=="
    assert not _tokens(f'      "integrity": "{integrity}",')  # a package's hash in package-lock.json
    assert _tokens("Bearer " + integrity[7:])  # the same characters without the sha512- prefix are not spared
    assert not _tokens("Try it: <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public).")
    assert _tokens("https://claude.ai/console/#token=7bCK2LKdQgEztQy4bYKKY2")


# --------------------------------------------------------------------------
# 6. packaging


def _sdist_includes() -> list[str]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        include: list[str] = tomllib.load(handle)["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    return include


def _shipped(path: Path) -> bool:
    """Whether ``path`` (inside the repository) is in the sdist's include list."""
    relative = path.resolve().relative_to(ROOT).as_posix()
    return any(
        relative == entry or relative.startswith(entry.rstrip("/") + "/") for entry in _sdist_includes()
    )


def test_the_sdist_ships_what_its_documents_link_to() -> None:
    # Packagers run the tests from the unpacked sdist: test_every_relative_link_resolves then needs
    # every file that a shipped document links to.
    problems = []
    for page in MARKDOWN:
        if not _shipped(page):
            continue
        for number, target in links(page):
            file_part = target.partition("#")[0]
            if not file_part or re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
                continue
            destination = (page.parent / file_part).resolve()
            if destination.is_relative_to(ROOT) and destination.exists() and not _shipped(destination):
                problems.append(f"{page.relative_to(ROOT)} line {number}: {target}")
    assert not problems, "linked from the sdist but left out of it:\n  " + "\n  ".join(problems)


def test_the_sdist_ships_what_the_tests_need() -> None:
    # pyproject.toml is always in an sdist; the generator is what test_the_capability_reference_* run.
    for needed in ("src", "tests", "docs", "examples", "scripts/gen_capability_docs.py"):
        assert _shipped(ROOT / needed), needed


def _pytest(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pytest in a child process with this repository's configuration, on ``tmp_path``.

    The configuration file lives outside ``tmp_path``, so pytest would otherwise treat every folder
    above ``tmp_path`` (the system's temporary folder included) as part of the run: it imports any
    conftest.py there and lists those folders while collecting (pytest before 8.2.1 stops with an error
    on a folder it may not read, such as the root-only /tmp/snap-private-tmp on GitHub's runners).
    ``--confcutdir`` keeps the run inside ``tmp_path``.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(tmp_path),
            "--confcutdir",
            str(tmp_path),
            "-p",
            "no:cacheprovider",
            "-q",
            *args,
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=tmp_path,
        check=False,
    )


def test_tests_marked_hardware_run_only_when_asked_for(tmp_path: Path) -> None:
    (tmp_path / "test_bench.py").write_text(
        "import pytest\n\n\n@pytest.mark.hardware\ndef test_needs_a_real_balance():\n"
        "    raise AssertionError('ran without being asked for')\n\n\ndef test_plain():\n    pass\n",
        encoding="utf-8",
    )
    default = _pytest(tmp_path)
    assert default.returncode == 0, default.stdout + default.stderr
    assert "1 passed, 1 deselected" in default.stdout, default.stdout
    asked = _pytest(tmp_path, "-m", "hardware")
    assert asked.returncode == 1 and "ran without being asked for" in asked.stdout, asked.stdout


def test_git_ignores_nothing_that_the_documents_and_the_dev_container_need() -> None:
    """A file that exists here but that ``.gitignore`` matches is never committed: links to it break
    for everyone else, and scripts that copy it fail.  (A rule ``demo/`` once matched ``examples/demo/``
    and ``docs/img/demo/`` as well as the folder it was meant for.)

    The browser demonstration's own ``.gitignore`` files keep its built sites and downloads out
    (``examples/browser/site/``, ``runtime/``, ``sdk/node_modules/``, ...); what they match inside that
    folder is checked by its own tests (``examples/browser/tests/test_build.py``), not here.  Every
    other rule is checked here, also for files in that folder.
    """
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout (a source distribution has no .gitignore to go wrong)")
    kept_out = {"__pycache__", "lab-state", "automations"}  # caches and what a run leaves behind
    wanted = [
        path.relative_to(ROOT).as_posix()
        for top in ("docs", "examples", ".devcontainer", "scripts")
        for path in sorted((ROOT / top).rglob("*"))
        if path.is_file()
        and not kept_out & set(path.relative_to(ROOT).parts)
        and not any(part.startswith(".") for part in path.relative_to(ROOT).parts[1:])
    ]
    assert "examples/demo/lab.yaml" in wanted and "docs/demo-runbook.md" in wanted
    try:
        answer = subprocess.run(
            ["git", "check-ignore", "--verbose", "-z", "--stdin"],
            input="\0".join(wanted),
            capture_output=True,
            text=True,
            cwd=ROOT,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("git is not installed")
    assert answer.returncode in (0, 1), answer.stderr
    fields = answer.stdout.split("\0")
    browser = "examples/browser/"
    ignored = [
        path
        for source, _line, pattern, path in zip(
            fields[0::4], fields[1::4], fields[2::4], fields[3::4], strict=False
        )
        if path
        and not pattern.startswith("!")  # a negated rule: the path is kept in
        and not (source.startswith(browser) and path.startswith(browser))
    ]
    assert not ignored, f".gitignore matches files the repository must ship: {ignored[:20]}"
