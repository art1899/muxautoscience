"""The scaffolds of ``labmux new-driver`` and ``labmux new-capability`` are code one would accept in review.

For three combinations of capabilities each: the generated Python package
passes ``ruff check``, ``ruff format --check`` and ``mypy --strict`` as it is
written, its own test passes, :func:`labmux.testing.check_driver` passes, and
``labmux check --driver`` runs and lists exactly what is unfinished.  The
generated YAML driver loads far enough for ``labmux check --driver`` to list
exactly the members still to be mapped.  The generated capability passes the
capability lint and the same tools.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from labmux import cli
from labmux.capability import capability_spec
from labmux.errors import ConfigurationError
from labmux.lint import lint_capability
from labmux.registry import load_python_file, registry, resolve_driver
from labmux.scaffold import Scaffold, new_capability, new_driver, unfinished_members
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio

BIN = Path(sys.executable).parent
COMBINATIONS: dict[str, list[str]] = {
    "acme.thermo_bath": ["temperature_control", "stirring", "door_control"],
    "acme.plate_reader": ["absorbance_reading", "fluorescence_reading", "shaking"],
    "acme.workcell": ["liquid_handling", "thermocycling", "signal_io", "syringe_pumping", "program_run"],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _tool(name: str) -> str:
    path = BIN / name
    if path.exists():
        return str(path)
    found = shutil.which(name)
    if found is None:
        pytest.skip(f"{name} is not installed")
    return found


def _run(args: Sequence[str], cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, **env}
    return subprocess.run(
        list(args), cwd=cwd, capture_output=True, text=True, timeout=300, env=environment, check=False
    )


def _members(capabilities: Sequence[str], *, required_only: bool) -> set[str]:
    """Every command and property of the capabilities (and of those they extend)."""
    names: set[str] = set()
    for cap_id in capabilities:
        for klass in registry.get("capabilities", cap_id).__mro__:
            if "capability_id" in vars(klass):
                spec = capability_spec(klass)
                members = set(spec.commands) | set(spec.properties)
                names |= members & set(spec.required) if required_only else members
    return names


@pytest.fixture(scope="module")
def packages(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Scaffold]:
    root = tmp_path_factory.mktemp("drivers")
    return {name: new_driver(name, caps, out=root) for name, caps in COMBINATIONS.items()}


# -- Python drivers --------------------------------------------------------------------------------


def test_a_driver_package_has_everything_a_driver_needs(packages: dict[str, Scaffold]) -> None:
    made = packages["acme.thermo_bath"]
    names = {p.relative_to(made.root).as_posix() for p in made.files}
    assert names == {
        "pyproject.toml",
        "README.md",
        "src/acme_thermo_bath/__init__.py",
        "src/acme_thermo_bath/py.typed",
        "src/acme_thermo_bath/driver.py",
        "tests/test_driver.py",
    }
    pyproject = (made.root / "pyproject.toml").read_text()
    assert '[project.entry-points."labmux.drivers"]' in pyproject
    assert '"acme.thermo_bath" = "acme_thermo_bath.driver:AcmeThermoBath"' in pyproject
    source = (made.root / "src/acme_thermo_bath/driver.py").read_text()
    assert "maturity = Maturity.EXPERIMENTAL" in source
    assert "def simulator(cls, options: BaseModel) -> BaseTransport | None:" in source
    # Signature and documentation come from the capability definition.
    assert (
        "async def start_stirring(self, speed_rpm: float, duration_s: float | None = None) -> None:" in source
    )
    assert "With duration_s the command lasts that long" in source
    assert "async def door_state(self) -> Literal[" in source
    assert (
        "Optional: delete this method if the instrument cannot do it." in source
    )  # door_control's are optional
    assert source.isascii()


def test_the_limits_template_names_each_command_once(packages: dict[str, Scaffold]) -> None:
    """Uncommented, the template is one dictionary entry per command: no limit is silently lost."""
    import ast

    for made in packages.values():
        source = next(p for p in made.files if p.name == "driver.py").read_text()
        block = source.split("    limits: ClassVar[", 1)[1].split("\n    }\n", 1)[0]
        lines = [line.replace("# ", "", 1) for line in block.splitlines()[1:] if line.strip().startswith("#")]
        assert lines, made.root
        text = "{\n" + "\n".join(lines).replace("...", "1") + "\n}"
        tree = ast.parse(text, mode="eval").body
        assert isinstance(tree, ast.Dict)
        keys = [key.value for key in tree.keys if isinstance(key, ast.Constant)]
        assert len(keys) == len(set(keys)) == len(tree.keys), keys


def test_generated_packages_pass_ruff_as_written(packages: dict[str, Scaffold]) -> None:
    ruff = _tool("ruff")
    for made in packages.values():
        lint = _run([ruff, "check", "--no-cache", "."], made.root)
        assert lint.returncode == 0, lint.stdout + lint.stderr
        layout = _run([ruff, "format", "--check", "--no-cache", "."], made.root)
        assert layout.returncode == 0, layout.stdout + layout.stderr


def test_a_driver_with_many_capabilities_is_still_formatted_as_ruff_wants(tmp_path: Path) -> None:
    # The class line outgrows one line: first the bases move to a line of their own, then one each.
    ruff = _tool("ruff")
    some = ["ph_sensing", "plate_peeling", "plate_sealing", "power_supply", "pressure_control", "pumping"]
    many = [*some, "program_run", "shaking", "stirring", "weighing", "door_control", "valve_switching"]
    for name, caps in {"acme.some": some, "acme.many": many}.items():
        made = new_driver(name, caps, out=tmp_path)
        source = (made.root / "src" / name.replace(".", "_") / "driver.py").read_text()
        assert max(map(len, source.splitlines())) <= 110 or "class Acme" not in max(
            source.splitlines(), key=len
        )
        lint = _run([ruff, "check", "--no-cache", "."], made.root)
        assert lint.returncode == 0, lint.stdout + lint.stderr
        layout = _run([ruff, "format", "--check", "--no-cache", "."], made.root)
        assert layout.returncode == 0, layout.stdout + layout.stderr


def test_generated_packages_pass_mypy_strict_as_written(
    packages: dict[str, Scaffold], tmp_path: Path
) -> None:
    mypy = _tool("mypy")
    for made in packages.values():
        checked = _run(
            [mypy, "--strict", "--cache-dir", str(tmp_path / "mypy"), "src", "tests"],
            made.root,
            MYPYPATH="src",
        )
        assert checked.returncode == 0, checked.stdout + checked.stderr


def test_the_generated_test_passes(packages: dict[str, Scaffold]) -> None:
    for made in packages.values():
        done = _run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
            made.root,
            PYTHONPATH="src",
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert "1 passed" in done.stdout


async def test_generated_drivers_pass_check_driver(packages: dict[str, Scaffold]) -> None:
    for name, made in packages.items():
        assert made.check_target is not None
        cls = resolve_driver(f"{made.check_target}:{cls_name(name)}")
        report = await check_driver(cls)
        assert report.ok, report.summary()
        assert not report.simulated  # honest: nothing could be run before there is a simulator
        assert any("no simulator()" in f.message for f in report.warnings)


def cls_name(name: str) -> str:
    return "".join(word.capitalize() for part in name.split(".") for word in part.split("_"))


@pytest.mark.parametrize("name", list(COMBINATIONS))
def test_labmux_check_lists_exactly_what_is_unfinished(
    packages: dict[str, Scaffold], name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    made = packages[name]
    code = cli.main(["check", "--driver", str(made.check_target)])
    out = capsys.readouterr().out
    assert code == 1
    line = next(line for line in out.splitlines() if "unfinished" in line)
    listed = set(line.split(": ", 1)[1].split(", "))
    assert listed == _members(COMBINATIONS[name], required_only=False) | {"stop"}
    assert "Not ready" in out


def test_unfinished_members_disappear_as_they_are_written(tmp_path: Path) -> None:
    made = new_driver("acme.stirrer", ["stirring"], out=tmp_path)
    assert made.check_target is not None
    source = made.check_target.read_text()
    done = source.replace(
        '        raise NotImplementedError("acme.stirrer: stop_stirring is not written yet")',
        '        await self.transport.ask("STOP")',
    )
    assert done != source
    finished = tmp_path / "finished.py"
    finished.write_text(done)
    module = load_python_file(finished)
    assert set(unfinished_members(module.AcmeStirrer)) == {"start_stirring", "stirring_speed_rpm", "stop"}
    # labmux's own drivers are finished.
    assert unfinished_members(resolve_driver("sim.heater_shaker")) == []


# -- YAML drivers ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "capabilities",
    [
        ["temperature_control", "stirring"],
        ["syringe_pumping", "valve_switching"],
        ["weighing", "door_control"],
    ],
)
def test_labmux_check_lists_exactly_the_members_a_yaml_driver_still_has_to_map(
    tmp_path: Path, capabilities: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    made = new_driver("acme.device", capabilities, out=tmp_path, yaml=True)
    assert made.check_target == tmp_path / "acme_device.yaml"
    text = made.check_target.read_text()
    assert text.startswith("# labmux-driver\n") and text.isascii()
    for member in _members(capabilities, required_only=False):
        assert f"# {member}:" in text  # every member, required or not, is outlined
    code = cli.main(["check", "--driver", str(made.check_target)])
    out = capsys.readouterr().out
    assert code == 1
    assert "CANNOT BE LOADED" in out
    named = set(re.findall(r"requires '([a-z0-9_]+)', which the file does not map", out))
    assert named == _members(capabilities, required_only=True)
    assert "stop (line" in out  # and the stop steps


# -- capabilities ----------------------------------------------------------------------------------


def test_a_generated_capability_passes_its_lint_test_and_the_tools(tmp_path: Path) -> None:
    made = new_capability("plasma_etching", out=tmp_path)
    assert {p.name for p in made.files} == {"plasma_etching.py", "test_plasma_etching.py"}
    module = load_python_file(tmp_path / "plasma_etching.py")
    from labmux.capabilities import STANDARD

    assert lint_capability(module.PlasmaEtching, library=STANDARD) == []
    spec = capability_spec(module.PlasmaEtching)
    assert set(spec.commands) == {"start_plasma_etching", "stop_plasma_etching"}
    # The folder has no configuration file of its own; --confcutdir keeps pytest from reading conftest.py
    # files in, and listing, the folders above it should one of them hold a pyproject.toml.
    here = ["--confcutdir", str(tmp_path)]
    done = _run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *here, "test_plasma_etching.py"],
        tmp_path,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    # The house style, checked with the configuration a driver package gets.
    config = tmp_path / "ruff.toml"
    config.write_text(
        'line-length = 110\ntarget-version = "py311"\nsrc = ["."]\n[lint]\n'
        'select = ["E", "F", "W", "I", "B", "UP", "N", "SIM", "RUF", "ASYNC", "PT", "C4", "PIE", "RET", "TID"]\n'
        '[lint.isort]\nknown-third-party = ["labmux"]\n'
    )
    ruff = _tool("ruff")
    for args in (["check", "--no-cache", "."], ["format", "--check", "--no-cache", "."]):
        result = _run([ruff, *args], tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
    mypy = _tool("mypy")
    checked = _run(
        [mypy, "--strict", "--disable-error-code", "empty-body", "--cache-dir", str(tmp_path / ".mypy"), "."],
        tmp_path,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


# -- refusals --------------------------------------------------------------------------------------


def test_names_and_capabilities_are_checked_before_anything_is_written(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="not a usable driver name") as info:
        new_driver("ThermoBath", ["stirring"], out=tmp_path)
    assert info.value.hint and "mylab.thermo_bath" in info.value.hint
    with pytest.raises(ConfigurationError, match="there is no capability 'stiring'") as info:
        new_driver("acme.x", ["stiring"], out=tmp_path)
    assert info.value.hint and "stirring" in info.value.hint
    with pytest.raises(ConfigurationError, match="at least one capability"):
        new_driver("acme.x", [], out=tmp_path)
    with pytest.raises(ConfigurationError, match="not a usable capability id"):
        new_capability("Plasma-Etching", out=tmp_path)
    with pytest.raises(ConfigurationError, match="there is a capability 'stirring' already"):
        new_capability("stirring", out=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_nothing_is_overwritten_without_force(tmp_path: Path) -> None:
    made = new_driver("acme.x", ["weighing"], out=tmp_path)
    readme = made.root / "README.md"
    readme.write_text("mine")
    with pytest.raises(ConfigurationError, match="exists already"):
        new_driver("acme.x", ["weighing"], out=tmp_path)
    assert readme.read_text() == "mine"
    new_driver("acme.x", ["weighing"], out=tmp_path, force=True)
    assert readme.read_text() != "mine"
    new_capability("plasma_etching", out=tmp_path)
    with pytest.raises(ConfigurationError, match="exists already"):
        new_capability("plasma_etching", out=tmp_path)


def test_an_extended_capability_is_not_listed_twice(tmp_path: Path) -> None:
    made = new_driver("acme.bath", ["temperature_sensing", "temperature_control"], out=tmp_path)
    assert made.check_target is not None
    source = made.check_target.read_text()
    assert "class AcmeBath(Device, TemperatureControl):" in source
    assert source.count("async def temperature_c(") == 1


# -- capabilities that are not part of the standard (final review) ---------------------------------


def test_a_capability_just_written_can_be_used_by_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["new-capability", "acme_osmometry"]) == 0
    capsys.readouterr()
    # By its id it is not known until a package registers it; the hint says both ways on.
    assert cli.main(["new-driver", "acme.osmometer", "--capability", "acme_osmometry"]) == 1
    err = capsys.readouterr().err
    assert "there is no capability 'acme_osmometry'" in err and "Did you mean" not in err
    assert "--capability ./acme_osmometry.py:AcmeOsmometry" in err and "pip install -e ." in err
    # By reference, as every other reference in labmux.
    assert (
        cli.main(["new-driver", "acme.osmometer", "--capability", "./acme_osmometry.py:AcmeOsmometry"]) == 0
    )
    out = capsys.readouterr().out
    assert "the driver imports AcmeOsmometry from acme_osmometry.py, which nothing installs yet" in out
    driver = (tmp_path / "acme-osmometer/src/acme_osmometer/driver.py").read_text()
    assert "from acme_osmometry import AcmeOsmometry" in driver
    assert "class AcmeOsmometer(Device, AcmeOsmometry):" in driver
    with pytest.raises(ConfigurationError, match="defines no 'Nope'"):
        new_driver("acme.x", ["./acme_osmometry.py:Nope"], out=tmp_path / "x")
    with pytest.raises(ConfigurationError, match="is not a capability definition"):
        new_driver("acme.x", ["labmux.device:Device"], out=tmp_path / "x")


def test_the_package_depends_on_the_distribution_of_each_capability_it_implements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_capability("acme_osmometry", out=tmp_path / "lib")
    monkeypatch.syspath_prepend(str(tmp_path / "lib"))
    # As an installed acme-labmux would declare it under the labmux.capabilities entry point.
    registry.register(
        "capabilities", "acme_osmometry", "acme_osmometry:AcmeOsmometry", origin="acme-labmux 0.3.1"
    )
    try:
        made = new_driver("acme.osm3000", ["acme_osmometry", "stirring"], out=tmp_path / "out")
    finally:
        registry.unregister("capabilities", "acme_osmometry")
    pyproject = (made.root / "pyproject.toml").read_text()
    assert 'dependencies = ["labmux>=0.1,<0.2", "acme-labmux>=0.3.1"]' in pyproject
    assert not any("nothing installs yet" in step for step in made.next_steps)
    readme = (made.root / "README.md").read_text()
    assert "github.com" not in readme and "](" not in readme.splitlines()[2]


def test_a_package_for_standard_capabilities_pins_the_labmux_minor_version(tmp_path: Path) -> None:
    import labmux

    made = new_driver("acme.stirrer", ["stirring"], out=tmp_path)
    major, minor = labmux.__version__.split(".")[:2]
    upper = f"{major}.{int(minor) + 1}" if major == "0" else str(int(major) + 1)
    pin = f"labmux>={major}.{minor},<{upper}"
    assert f'dependencies = ["{pin}"]' in (made.root / "pyproject.toml").read_text()
