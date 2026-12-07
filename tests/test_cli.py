"""The ``labmux`` command line, run the way a user runs it.

Every test starts in an empty temporary directory.  Commands are run through
``labmux.cli.main([...])`` (one ``asyncio.run``, as the console script does)
or, for those that serve until stopped, through ``labmux.cli.amain`` inside
the test's event loop on a free loopback port.  ``labmux mcp`` speaks its
protocol on stdout, so it is also run as a real subprocess.  No test talks to
a model provider: chats use the ``scripted`` backend.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import jsonschema
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

import labmux
import labmux.chat as chat_module
from labmux import cli
from labmux.config import build_lab
from labmux.errors import ConfigurationError
from labmux.registry import registry

REPO = Path(__file__).resolve().parents[1]
EXAMPLES = REPO / "examples"

SCRIPTED_AGENT = """
agent:
  backend: scripted
  options:
    steps: ["Everything on the bench is simulated."]
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def instant_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests answer approval prompts at once (tests/test_chat.py covers the time a person needs to read)."""
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 0.0)


@pytest.fixture
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working directory, with no configuration from the environment."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LABMUX_CONFIG", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    return tmp_path


def without_agent_section(text: str) -> str:
    """``text`` (a lab configuration) without its top-level ``agent:`` section."""
    kept: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        if line.startswith("agent:"):
            inside = True
            continue
        if inside and (not line.strip() or line[0] in " \t"):
            continue  # the section's own lines: indented, or blank
        inside = False
        kept.append(line)
    return "".join(kept)


@pytest.fixture
def demo(here: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """``labmux init`` in the empty directory; returns the configuration's path.

    The demo bench comes with an ``agent:`` section (instructions for the
    model); it is taken out here, because the tests that need one append
    their own, and a key written twice is refused.
    """
    assert cli.main(["init"]) == 0
    capsys.readouterr()
    path = here / "lab.yaml"
    assert "\nagent:\n" in path.read_text()
    path.write_text(without_agent_section(path.read_text()))
    return path


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


async def arun(*argv: str, stop: asyncio.Event | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await cli.amain(list(argv), stop=stop, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _http(method: str, url: str, *, token: str | None = None, body: object = None) -> tuple[int, Any]:
    """One request to a local server, never through a proxy."""
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        exc.close()
        try:
            return exc.code, json.loads(raw) if raw else None
        except ValueError:
            return exc.code, raw.decode(errors="replace")


async def http(method: str, url: str, *, token: str | None = None, body: object = None) -> tuple[int, Any]:
    return await asyncio.to_thread(_http, method, url, token=token, body=body)


@contextlib.asynccontextmanager
async def serving(*argv: str) -> AsyncIterator[tuple[dict[str, Any], io.StringIO, io.StringIO]]:
    """Run a serving command (``serve``, ``chat --console`` ...) until the block ends."""
    stop = asyncio.Event()
    out, err = io.StringIO(), io.StringIO()
    task = asyncio.create_task(cli.amain(list(argv), stop=stop, stdout=out, stderr=err))
    file = Path(".labmux/console.json")
    with anyio.fail_after(20):
        while not file.exists():
            assert not task.done(), f"exited early: {task.result()} {err.getvalue()}"
            await asyncio.sleep(0.01)
    data = json.loads(file.read_text())
    try:
        yield data, out, err
    finally:
        stop.set()
        with anyio.fail_after(20):
            code = await task
        assert code == 0, err.getvalue()


async def started(command: str) -> None:
    """Wait until the audit log says that a command has started."""
    log = Path(".labmux/audit.jsonl")

    def seen() -> bool:
        if not log.exists():
            return False
        records = [json.loads(line) for line in log.read_text().splitlines() if line.endswith("}")]
        return any(r["event"] == "command.started" and r.get("command") == command for r in records)

    with anyio.fail_after(20):
        while not seen():
            await asyncio.sleep(0.01)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Pretend a person is at a terminal and will type ``text``."""

    def typed(text: str) -> None:
        monkeypatch.setattr(cli, "_terminal", lambda: True)
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))

    return typed


# -- the program itself ----------------------------------------------------------------------------


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--version")
    assert code == 0
    assert labmux.__version__ in out


def test_python_dash_m_works(here: Path) -> None:
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "labmux", "--version"], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0
    assert done.stdout.strip() == f"labmux {labmux.__version__}"


def test_without_a_command_the_help_is_shown_with_status_2(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys)
    assert code == 2
    assert "labmux init" in err and out == ""


def test_every_command_has_a_summary_and_its_own_help_with_an_example(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "--help")
    assert code == 0
    commands = [
        "init", "check", "chat", "serve", "mcp", "console", "devices", "describe", "call", "read",
        "plugins", "spec", "audit", "estop", "new-driver", "new-capability",
    ]  # fmt: skip
    for command in commands:
        # Its summary follows on the same line, or (a long name, as Python 3.11 lays it out) the next.
        assert re.search(rf"\n    {re.escape(command)}\s+\S", out), command
        code, text, _ = run(capsys, command, "--help")
        assert code == 0
        assert "example:\n  labmux " in text, command


def test_a_usage_error_exits_with_2(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "devices", "--no-such-option")
    assert code == 2
    assert "unrecognized arguments" in err


# -- init ------------------------------------------------------------------------------------------


def test_init_writes_the_demo_bench_and_says_what_to_do_next(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "init")
    assert code == 0, err
    written = (here / "lab.yaml").read_text()
    shipped = (REPO / "src/labmux/templates/demo_lab.yaml").read_text()
    assert written == shipped
    assert "labmux check" in out and "labmux chat" in out and "labmux serve" in out
    assert "-c " not in out  # written here: no -c needed


def test_init_never_overwrites_without_force(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    demo.write_text("# mine\n")
    code, _, err = run(capsys, "init")
    assert code == 1
    assert "error: " in err and "hint: " in err and "--force" in err
    assert demo.read_text() == "# mine\n"
    code, _, _ = run(capsys, "init", "--force")
    assert code == 0
    assert demo.read_text() != "# mine\n"


def test_init_into_a_directory_names_it_in_the_next_commands(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "init", "bench")
    assert code == 0
    assert (here / "bench" / "lab.yaml").is_file()
    assert f"labmux check -c {Path('bench') / 'lab.yaml'}" in out


def test_init_says_clearly_when_the_template_is_missing(
    here: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.resources

    def missing(package: str) -> Any:
        raise ModuleNotFoundError(package)

    monkeypatch.setattr(importlib.resources, "files", missing)
    code, _, err = run(capsys, "init")
    assert code == 1
    assert "demo configuration is missing" in err and "hint: Reinstall labmux" in err
    assert not (here / "lab.yaml").exists()


# -- finding and validating the configuration ------------------------------------------------------


def test_without_a_configuration_the_error_says_how_to_get_one(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in (["devices"], ["check"], ["read", "x"], ["estop", "status"], ["chat", "-p", "hi"]):
        code, out, err = run(capsys, *command)
        assert code == 1, command
        assert out == ""
        assert "error: no lab configuration found" in err
        assert "hint: Run 'labmux init'" in err


def test_the_configuration_is_found_through_labmux_config(
    demo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("LABMUX_CONFIG", str(demo))
    code, out, _ = run(capsys, "devices", "--json")
    assert code == 0
    assert json.loads(out)["lab"] == "Demo bench"
    monkeypatch.setenv("LABMUX_CONFIG", str(tmp_path / "nope.yaml"))
    code, _, err = run(capsys, "devices")
    assert code == 1 and "LABMUX_CONFIG" in err and "hint: " in err
    code, _, err = run(capsys, "devices", "-c", str(tmp_path / "missing.yaml"))
    assert code == 1 and "there is no lab configuration at" in err


def test_a_configuration_with_several_mistakes_reports_all_of_them(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (here / "lab.yaml").write_text(
        "devices:\n"
        "  one: {driver: sim.no_such_thing}\n"
        "  two: {driver: sim.balance, options: {no_such_option: 1}}\n"
        "  three: {driver: sim.heater_shakr}\n"
    )
    code, _, err = run(capsys, "check")
    assert code == 1
    assert "sim.no_such_thing" in err and "no_such_option" in err and "sim.heater_shakr" in err
    assert "did you mean 'sim.heater_shaker'" in err
    (here / "lab.yaml").write_text("lab: {name: x, colour: blue}\ndevices: {a: {}}\n")
    code, _, err = run(capsys, "check")
    assert code == 1
    assert "lab.colour" in err and "devices.a.driver" in err


def test_check_validates_the_demo_bench(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "check")
    assert code == 0, out + err
    assert "valid" in out and "SIMULATED" in out and "All checks passed." in out
    code, out, _ = run(capsys, "check", "--json")
    report = json.loads(out)
    assert report["ok"] is True and report["simulated"] is True
    assert len(report["drivers"]) == 11


@pytest.mark.parametrize("example", ["full_bench.yaml", "mixed_lab.yaml"])
def test_check_validates_the_examples(here: Path, capsys: pytest.CaptureFixture[str], example: str) -> None:
    code, out, err = run(capsys, "check", "-c", str(EXAMPLES / example), "--json")
    assert code == 0, out + err
    assert json.loads(out)["ok"] is True


def test_devices_and_describe_without_connecting(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "devices")
    assert code == 0
    assert "heater_shaker" in out and "SIMULATED" in out and "sim.heater_shaker" in out
    code, out, _ = run(capsys, "devices", "--json")
    devices = json.loads(out)["devices"]
    assert {d["id"] for d in devices} >= {"liquid_handler", "balance", "incubator"}
    shaker = next(d for d in devices if d["id"] == "heater_shaker")
    assert shaker["simulated"] is True and "shaking" in shaker["capabilities"]
    code, out, _ = run(capsys, "describe", "heater_shaker")
    assert code == 0
    assert "set_temperature" in out and "temperature_c: number [degC], 30 to 70 degC" in out
    assert "risk" in out and "properties:" in out
    code, out, _ = run(capsys, "describe", "heater_shaker", "--json")
    assert json.loads(out)["commands"]["set_temperature"]["risk"] == "low"
    code, out, err = run(capsys, "describe", "heater_shakr")
    assert code == 1 and out == ""
    assert "error: no device with id 'heater_shakr'" in err and "did you mean 'heater_shaker'" in err
    assert not (demo.parent / ".labmux" / "lab.lock").exists() or "pid" not in err


# -- check --driver --------------------------------------------------------------------------------


def test_check_driver_runs_a_declarative_files_checks(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = REPO / "src/labmux/drivers/definitions/scpi_power_supply.yaml"
    code, out, err = run(capsys, "check", "--driver", str(path))
    assert code == 0, out + err
    assert "ok checks[0]" in out and "All checks passed." in out
    code, out, _ = run(capsys, "check", "--driver", "namur.hotplate_stirrer", "--json")
    report = json.loads(out)
    assert report["ok"] is True and report["drivers"][0]["checks"]
    assert all(check["passed"] for check in report["drivers"][0]["checks"])


def test_check_driver_reports_a_failing_check(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = (REPO / "src/labmux/drivers/definitions/namur_hotplate_stirrer.yaml").read_text()
    broken = here / "broken.yaml"
    marker = "    exchange: [["
    index = text.index(marker, text.index("checks:"))
    # The first check now expects a reply the driver will not accept as the one listed.
    broken.write_text(
        text[: index + len(marker)] + '"NO_SUCH_COMMAND", null], [' + text[index + len(marker) :]
    )
    code, out, _ = run(capsys, "check", "--driver", str(broken))
    assert code == 1
    assert "FAIL checks[0]" in out and "Not ready" in out


def test_check_driver_says_which_options_are_missing(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "check", "--driver", "newera.ne1000")
    assert code == 1
    assert "syringe_diameter_mm" in out and "syringe_volume_ml" in out and "--option" in out
    code, out, err = run(
        capsys,
        "check", "--driver", "newera.ne1000", "--option", "syringe_diameter_mm=14.5", "--option", "syringe_volume_ml=10",
    )  # fmt: skip
    assert code == 0, out + err
    assert "newera.ne1000: ok" in out
    code, _, err = run(capsys, "check", "--driver", "newera.ne1000", "--option", "no-equals-sign")
    assert code == 2 and "KEY=VALUE" in err


def test_check_driver_with_an_unknown_driver(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "check", "--driver", "sim.balanse")
    assert code == 1
    assert "CANNOT BE LOADED" in out and "did you mean 'sim.balance'" in out
    code, out, _ = run(capsys, "check", "--driver", "./nothing_here.yaml")
    assert code == 1 and "there is no file" in out


def test_check_connect_reads_every_device_once(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "check", "--connect")
    assert code == 0, out + err
    assert "balance [simulated, sim.balance]: idle" in out
    assert "weight_g = " in out


def test_check_connect_to_real_instruments_needs_a_yes(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A real instrument that is switched off: nothing listens on its port.
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (here / "lab.yaml").write_text(
        "policy: {}\n".replace("policy: {}\n", "")
        + "safety: {connect_timeout_s: 2}\n"
        + "devices:\n"
        + "  balance_1:\n"
        + "    driver: mettler.sics_balance\n"
        + f"    transport: {{type: tcp, host: 127.0.0.1, port: {port}}}\n"
        + "  shaker_1: {driver: sim.heater_shaker}\n"
    )
    code, out, err = run(capsys, "check", "--connect")
    assert code == 1
    assert "balance_1" in err and "--yes" in err
    code, out, err = run(capsys, "check", "--connect", "--yes")
    assert code == 1
    assert "balance_1 [REAL, mettler.sics_balance]: error" in out and "OUT OF SERVICE" in out
    assert "out of service" not in err  # the report shows the problem; it is not printed twice
    assert "shaker_1 [simulated, sim.heater_shaker]: idle" in out  # the others still start
    code, out, err = run(capsys, "check", "--driver", "mettler.sics_balance", "--connect", "--yes")
    assert code == 1
    assert "balance_1" in out and "shaker_1" not in out


# -- operating the lab: call, read, chat -----------------------------------------------------------


def test_read_and_call_through_the_safety_pipeline(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "read", "heater_shaker")
    assert code == 0
    assert "temperature_c = " in out and "degC" in out
    assert "target_temperature_c = null\n" in out  # no unit after a value that is not there
    code, out, _ = run(capsys, "read", "heater_shaker", "plate_locked", "--json")
    assert json.loads(out)["properties"]["plate_locked"]["value"] in (True, False)
    code, out, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=37")
    assert code == 0, err
    assert "succeeded" in out
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=37", "--json")
    assert json.loads(out)["status"] == "succeeded"
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65", "--dry-run")
    assert code == 0 and "would be asked to approve it" in out and "Nothing was sent" in out
    audit = [json.loads(line) for line in (demo.parent / ".labmux/audit.jsonl").read_text().splitlines()]
    calls = [r for r in audit if r["event"] == "command.succeeded"]
    assert calls and calls[-1]["actor"] and calls[-1]["source"] == "terminal"


def test_call_failure_paths(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=650")
    assert code == 1 and "above the maximum of 70" in err and "hint: " in err
    code, _, err = run(capsys, "call", "heater_shaker", "set_temprature", "temperature_c=37")
    assert code == 1 and "did you mean 'set_temperature'" in err
    code, _, err = run(capsys, "call", "heater_shaker", "set_temperature", "37")
    assert code == 2 and "name=value" in err
    # The same parameter twice: which was meant?  Refused, nothing is started.
    code, _, err = run(
        capsys, "call", "heater_shaker", "set_temperature", "temperature_c=37", "temperature_c=38"
    )
    assert code == 2 and "error: temperature_c is given twice (37 and 38)" in err
    log = demo.parent / ".labmux/audit.jsonl"
    records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    assert not [r for r in records if r.get("params") == {"temperature_c": 38}]  # nothing was requested
    # Above the approval threshold and no person at this terminal: refused, nothing sent.
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 1
    assert "denied" in out and "no approval channel" in out and "Nothing was sent" in out
    code, _, err = run(capsys, "read", "heater_shaker", "no_such_property")
    assert code == 1 and "no_such_property" in err


def test_call_asks_the_person_at_the_terminal(
    demo: Path, capsys: pytest.CaptureFixture[str], terminal: Callable[[str], None]
) -> None:
    terminal("yes\n")
    code, out, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 0, out + err
    # stdout is not a terminal here (it is captured, as with "> result.txt"): the prompt must not go
    # where the person cannot see it, so it is on stderr and the result alone on stdout.
    assert "APPROVAL NEEDED" in err and "To approve, type: yes" in err
    assert "APPROVAL NEEDED" not in out and "succeeded" in out
    terminal("no too hot today\n")
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 1 and "denied" in out
    # The hints speak to the person at the terminal, who is the operator.
    assert "hint: You refused it, so nothing was sent." in out and "Ask the operator" not in out
    terminal("ok\n")
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 1
    assert "hint: You typed 'ok'; this request is approved only by typing 'yes'. Run the command again" in out


def test_call_without_a_terminal_says_how_the_operator_gets_asked(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 1 and "no approval channel is attached" in out
    assert "hint: This command needs your approval" in out and "Run it in a terminal" in out
    assert "Ask the operator" not in out and "Nothing was sent to the instrument." in out
    code, out, _ = run(capsys, "call", "--json", "heater_shaker", "set_temperature", "temperature_c=65")
    assert code == 1 and json.loads(out)["error"]["code"] == "approval_unavailable"  # unchanged for programs


def test_chat_one_shot_with_the_configured_backend(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    demo.write_text(demo.read_text() + SCRIPTED_AGENT)
    code, out, err = run(capsys, "chat", "-p", "What is on the bench?")
    assert code == 0, out + err
    assert "Everything on the bench is simulated." in out
    assert "SIMULATED - no real hardware" in out
    code, _, err = run(capsys, "chat", "-p", "hi", "--backend", "antropic")
    assert code == 1 and "unknown backend 'antropic'" in err and "did you mean 'anthropic'" in err


def test_chat_limits_from_the_configuration_are_checked(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    demo.write_text(demo.read_text() + SCRIPTED_AGENT + "  limits: {max_tool_calls: 3}\n")
    code, _, err = run(capsys, "chat", "-p", "hi")
    assert code == 1 and "agent.limits" in err and "max_tool_calls_per_turn" in err


@pytest.mark.anyio
async def test_a_lab_operated_by_another_process_is_refused_with_the_way_to_it(demo: Path) -> None:
    lab = build_lab(demo)
    async with lab:
        code, out, err = await arun("read", "balance")
        assert code == 1 and out == ""
        assert "already being operated by another labmux process" in err
        assert "has no operator console" in err
    lab = build_lab(demo)
    async with lab:
        Path(".labmux/console.json").write_text(
            json.dumps({"url": "http://127.0.0.1:9", "token": "t" * 43, "pid": os.getpid(), "started_at": 0})
        )
        code, _, err = await arun("call", "balance", "tare")
        assert code == 1
        assert "operator console at http://127.0.0.1:9/" in err and "labmux console" in err
        assert "t" * 43 not in err


@pytest.mark.anyio
async def test_leaving_with_active_jobs_lists_them_and_stops_nothing_without_a_terminal(demo: Path) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        arun("call", "hotplate", "start_stirring", "speed_rpm=300", "duration_s=3600", stop=stop)
    )
    await started("start_stirring")
    stop.set()
    code, _, err = await task
    assert code == 130
    assert "1 job(s) are still active" in err and "hotplate" in err
    assert "devices that may still be running: hotplate" in err
    assert "Stop all devices now" not in err
    audit = (demo.parent / ".labmux/audit.jsonl").read_text()
    assert "estop.engaged" not in audit


@pytest.mark.anyio
async def test_leaving_with_active_jobs_asks_once_and_stops_everything_on_yes(
    demo: Path, terminal: Callable[[str], None]
) -> None:
    terminal("y\n")
    stop = asyncio.Event()
    task = asyncio.create_task(
        arun("call", "hotplate", "start_stirring", "speed_rpm=300", "duration_s=3600", stop=stop)
    )
    await started("start_stirring")
    stop.set()
    code, _, err = await task
    assert code == 130
    assert "Stop all devices now? [y/N]" in err
    assert "stays engaged until an operator resets it" in err
    assert "accepted the stop:" in err and "hotplate" in err
    assert json.loads((demo.parent / ".labmux/estop.json").read_text())["engaged"] is True


# -- serve, console, estop through the running lab -------------------------------------------------


@pytest.mark.anyio
async def test_serve_with_mcp_on_a_free_port(demo: Path) -> None:
    demo.write_text(demo.read_text() + SCRIPTED_AGENT)
    state = demo.parent / ".labmux"
    async with serving("serve", "--port", "0", "--mcp") as (info, out, err):
        file = state / "console.json"
        # Windows has no such modes: the file gets the permissions of its directory (labmux.safety.lock).
        posix = os.name == "posix"
        assert not posix or stat.S_IMODE(file.stat().st_mode) == 0o600
        assert set(info) >= {"url", "token", "pid", "started_at"} and info["pid"] == os.getpid()
        url, token = info["url"], info["token"]
        said = err.getvalue()
        assert "SIMULATED" in said
        assert f"Operator console: {url}/#token={token}" in said
        assert said.count(token) == 1  # the sign-in link, nowhere else
        assert out.getvalue() == ""
        assert f"MCP endpoint: {url}/mcp" in said and "mcp-client-token" in said
        client_file = state / "mcp-client-token"
        client = client_file.read_text().strip()
        assert not posix or stat.S_IMODE(client_file.stat().st_mode) == 0o600
        assert client not in said
        status, session = await http("GET", f"{url}/api/session", token=token)
        assert status == 200 and session["lab"]["name"] == "Demo bench"
        status, _ = await http("GET", f"{url}/api/session")
        assert status == 401
        status, _ = await http("POST", f"{url}/mcp", body={})
        assert status == 401  # the MCP endpoint has its own token
        status, _ = await http("POST", f"{url}/mcp", token=token, body={})
        assert status == 401  # ... and it is not the operator's
        hello = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        }
        status, _ = await asyncio.to_thread(_mcp_post, f"{url}/mcp", client, hello)
        assert status == 200
        # `labmux console --print` finds the running console.
        code, printed, _ = await arun("console", "--print")
        assert code == 0 and printed.strip() == f"{url}/#token={token}"
        # `labmux estop` goes through the running lab, which stops its devices.
        code, printed, _ = await arun("estop", "engage", "testing", "the", "stop")
        assert code == 0, printed
        assert "running lab stopped its devices" in printed and "accepted the stop" in printed
        status, lab_status = await http("GET", f"{url}/api/status", token=token)
        assert lab_status["emergency_stop"]["engaged"] is True
        assert lab_status["emergency_stop"]["reason"] == "testing the stop"
        code, printed, _ = await arun("estop", "status")
        assert "ENGAGED" in printed and f"its console: {url}/" in printed
        # A watchdog that passes a whole log excerpt as the reason still stops the lab.
        code, printed, _ = await arun("estop", "engage", "\u00e9" * 70_000)
        assert code == 0 and "accepted the stop" in printed, printed
        # The log is UTF-8 on every platform; read_text() alone would use the locale's code page on Windows.
        audit = (state / "audit.jsonl").read_text(encoding="utf-8")
        records = [json.loads(line) for line in audit.splitlines()]
        engaged = [r for r in records if r["event"] == "estop.engaged"]
        assert len(engaged) == 2 and engaged[-1]["reason"].startswith("\u00e9" * 100)
    assert not (state / "console.json").exists()
    assert "Stopping" in err.getvalue()
    # The client token survives a restart; --rotate-client-token replaces it.
    async with serving("serve", "--port", "0", "--mcp", "--no-chat"):
        assert client_file.read_text().strip() == client
    async with serving("serve", "--port", "0", "--mcp", "--no-chat", "--rotate-client-token"):
        assert client_file.read_text().strip() != client


def _mcp_post(url: str, token: str, body: object) -> tuple[int, str]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=30) as response:
        return response.status, response.read(4096).decode(errors="replace")


@pytest.mark.anyio
async def test_estop_reset_through_the_running_lab_needs_the_word_reset(
    demo: Path, terminal: Callable[[str], None]
) -> None:
    async with serving("serve", "--port", "0", "--no-chat") as (info, _, _):
        code, _, _ = await arun("estop", "engage")
        assert code == 0
        terminal("reset\n")
        code, out, err = await arun("estop", "reset", "--note", "checked the bench", "--operator", "kim")
        assert code == 0, out + err
        assert "released" in out
        _, lab_status = await http("GET", f"{info['url']}/api/status", token=info["token"])
        assert lab_status["emergency_stop"]["engaged"] is False
    audit = [json.loads(line) for line in (demo.parent / ".labmux/audit.jsonl").read_text().splitlines()]
    reset = [r for r in audit if r["event"] == "estop.reset"]
    assert reset and reset[-1]["actor"] == "kim" and reset[-1]["note"] == "checked the bench"


@pytest.mark.anyio
async def test_a_lab_served_under_the_stop_connects_its_instruments_when_it_is_reset(
    demo: Path, terminal: Callable[[str], None]
) -> None:
    assert (await arun("estop", "engage", "spill on the bench"))[0] == 0  # saved: the next start is stopped
    async with serving("serve", "--port", "0", "--no-chat") as (info, _, err):
        assert "not connected while the emergency stop is engaged: " in err.getvalue()
        _, lab_status = await http("GET", f"{info['url']}/api/status", token=info["token"])
        assert (
            lab_status["devices"]["balance"]["connection"] == "not connected: the emergency stop is engaged"
        )
        terminal("reset\n")
        code, out, said = await arun("estop", "reset", "--note", "bench dried", "--operator", "kim")
        assert code == 0, out + said
        assert "Resetting connects the instruments that were not connected" in said
        # Named before the question, as /reset in the chat and the console name them (L5), each with
        # what its driver declares connecting does (V2): the demo's simulations declare nothing.
        warning = said.split("Reset the emergency stop as")[0]
        nothing = "its driver declares no effect of connecting (it may still initialise the instrument)"
        assert f"  balance - {nothing}" in warning and f"  heater_shaker - {nothing}" in warning
        assert "released" in out and "connected: " in out and "balance" in out.split("connected: ")[1]
        _, lab_status = await http("GET", f"{info['url']}/api/status", token=info["token"])
        assert lab_status["devices"]["balance"]["state"] == "idle"


@pytest.mark.anyio
async def test_chat_with_a_console(demo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import labmux.chat

    demo.write_text(demo.read_text() + SCRIPTED_AGENT)
    seen: dict[str, Any] = {}

    async def chat(lab: Any, toolset: Any, factory: Any, **options: Any) -> int:
        # While the chat runs, the same process hosts the console and says where it is.
        info = json.loads(Path(".labmux/console.json").read_text())
        seen["status"], seen["session"] = await http("GET", f"{info['url']}/api/session", token=info["token"])
        seen["options"] = options
        seen["backend"] = factory()
        return 0

    monkeypatch.setattr(labmux.chat, "run_chat", chat)
    code, _, err = await arun("chat", "--console", "0", "--operator", "kim", "--show-thinking")
    assert code == 0, err
    assert seen["status"] == 200 and seen["session"]["chat"]["available"] is True
    assert seen["options"]["operator"] == "kim" and seen["options"]["show_thinking"] is True
    assert seen["options"]["prompt"] is None
    assert type(seen["backend"]).__name__ == "ScriptedBackend"
    assert "Operator console: http://127.0.0.1:" in err
    assert not Path(".labmux/console.json").exists()


def test_serve_refuses_other_hosts_without_allow_remote(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(capsys, "serve", "--host", "0.0.0.0", "--port", "0")
    assert code == 1
    assert "refusing to serve" in err and "--allow-remote" in err
    assert not (demo.parent / ".labmux" / "audit.jsonl").exists()  # the lab was not even started


@pytest.mark.anyio
async def test_serve_on_another_host_warns_prominently(demo: Path) -> None:
    async with serving("serve", "--host", "0.0.0.0", "--port", "0", "--allow-remote", "--no-chat") as (
        _,
        _,
        err,
    ):
        said = err.getvalue()
        assert "WARNING: labmux does not provide TLS" in said
        assert "controls the lab" in said


def test_mcp_clients_are_given_a_console_address_a_person_can_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "lab-pc")
    assert cli._reachable_url("127.0.0.1", 8797, ()) == "http://127.0.0.1:8797/"
    assert cli._reachable_url("0.0.0.0", 8797, ()) == "http://lab-pc:8797/"  # not 0.0.0.0
    assert cli._reachable_url("0.0.0.0", 8797, ["lab-pc.example", "x"]) == "http://lab-pc.example:8797/"
    assert cli._reachable_url("::", 41234, ()) == "http://lab-pc:41234/"
    assert cli._reachable_url("::1", 41234, ()) == "http://[::1]:41234/"


def test_serve_without_the_web_extra_says_what_to_install(
    demo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "starlette" else real(name, *a)
    )
    code, _, err = run(capsys, "serve", "--port", "0")
    assert code == 1
    assert "starlette" in err and "pip install 'labmux[web]'" in err
    # Every missing extra in one message, not one per attempt.
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name in ("starlette", "mcp") else real(name, *a)
    )
    code, _, err = run(capsys, "serve", "--mcp", "--no-chat", "--port", "0")
    assert code == 1 and "'starlette' and 'mcp', which are not installed" in err
    assert "pip install 'labmux[web,mcp]'" in err
    code, _, err = run(capsys, "mcp", "--console")
    assert code == 1 and "pip install 'labmux[mcp,web]'" in err


@pytest.mark.anyio
async def test_the_console_shows_the_remedy_that_matches_why_there_is_no_chat(demo: Path) -> None:
    async with serving("serve", "--port", "0", "--no-chat") as (console, _, _):
        _, session = await http("GET", f"{console['url']}/api/session", token=console["token"])
        assert session["chat"] == {
            "available": False,
            "reason": "The console was started with --no-chat.",
            "remedies": ["Start 'labmux serve' again without --no-chat."],
        }
    # A backend that cannot be made: its own hint is the remedy, and nothing else is offered.
    with demo.open("a") as config:
        config.write("agent:\n  backend: scripted\n  options: {no_such_option: 1}\n")
    async with serving("serve", "--port", "0") as (console, _, err):
        _, session = await http("GET", f"{console['url']}/api/session", token=console["token"])
        chat = session["chat"]
        assert chat["available"] is False and "does not accept these settings" in chat["reason"]
        assert chat["remedies"] == ["Check agent.options and agent.model in the lab configuration."]
        assert "pip install" not in json.dumps(chat) and "ANTHROPIC_API_KEY" not in json.dumps(chat)
        assert "warning: the browser chat is not available" in err.getvalue()


@pytest.mark.anyio
async def test_serve_open_says_when_no_browser_could_be_opened(
    demo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: False)  # no display here
    async with serving("serve", "--port", "0", "--no-chat", "--open") as (_, _, err):
        with anyio.fail_after(10):
            while "No browser could be opened here" not in err.getvalue():
                await asyncio.sleep(0.01)
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: True)
    async with serving("serve", "--port", "0", "--no-chat", "--open") as (console, _, err):
        with anyio.fail_after(10):
            while "Opened the console" not in err.getvalue():
                await asyncio.sleep(0.01)
        assert console["url"] in err.getvalue()


def test_console_without_a_running_lab(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "console", "--print")
    assert code == 1 and out == ""
    assert "no labmux process is running this lab" in err and "labmux serve" in err
    # A console.json that a crashed process left behind is not believed, and is cleaned up.
    state = demo.parent / ".labmux"
    state.mkdir(exist_ok=True)
    (state / "console.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9", "token": "x" * 43, "pid": 1})
    )
    code, out, err = run(capsys, "console", "--print")
    assert code == 1 and "x" * 43 not in out + err
    assert not (state / "console.json").exists()


# -- estop without a running lab -------------------------------------------------------------------


def test_estop_without_a_running_lab(
    demo: Path, capsys: pytest.CaptureFixture[str], terminal: Callable[[str], None]
) -> None:
    code, out, _ = run(capsys, "estop", "status")
    assert code == 0 and "released" in out and "No labmux process" in out
    code, out, _ = run(capsys, "estop", "engage", "water", "on", "the", "floor")
    assert code == 0 and "the next start of the lab comes up stopped" in out
    code, out, _ = run(capsys, "estop", "status", "--json")
    latch = json.loads(out)["emergency_stop"]
    assert latch["engaged"] is True and latch["reason"] == "water on the floor"
    # The next start comes up stopped.
    code, out, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=37")
    assert code == 1 and "THE EMERGENCY STOP IS ENGAGED" in err
    # Reset: never without a terminal, never without the note, never without the word.
    code, _, err = run(capsys, "estop", "reset", "--note", "floor dried")
    assert code == 1 and "needs a person at a terminal" in err
    terminal("reset\n")
    code, _, err = run(capsys, "estop", "reset")
    assert code == 2 and "--note" in err
    terminal("yes\n")
    code, out, err = run(capsys, "estop", "reset", "--note", "floor dried")
    assert code == 1 and "Not reset" in err
    terminal("reset\n")
    code, out, err = run(capsys, "estop", "reset", "--note", "floor dried", "--operator", "kim")
    assert code == 0, err
    assert "released" in out and "kim" in out
    code, out, _ = run(capsys, "estop", "status")
    assert out.startswith("released")
    audit = [json.loads(line) for line in (demo.parent / ".labmux/audit.jsonl").read_text().splitlines()]
    assert [r["event"] for r in audit if r["event"].startswith("estop.")][-2:] in (
        ["estop.completed", "estop.reset"],
        ["estop.engaged", "estop.reset"],
    )


def test_estop_reset_without_a_running_lab_says_what_the_next_start_connects(
    here: Path, capsys: pytest.CaptureFixture[str], terminal: Callable[[str], None]
) -> None:
    from labmux.drivers.mettler import MtSicsBalance

    (here / "lab.yaml").write_text(
        "devices:\n"
        "  balance_1:\n    driver: mettler.sics_balance\n    transport: {type: tcp, host: 127.0.0.1, port: 9}\n"
        "  scale:\n    driver: sim.balance\n"
        "  bath:\n    driver: acme.thermo_bath\n"
    )
    assert run(capsys, "estop", "engage", "spill")[0] == 0
    terminal("no\n")
    code, _, err = run(capsys, "estop", "reset", "--note", "bench dried")
    assert code == 1 and "Not reset" in err
    before = err.split("Reset the emergency stop as")[0]
    assert "Resetting connects the instruments that were not connected while the stop was engaged" in before
    assert f"  balance_1 - {MtSicsBalance.connect_effects.strip()}" in before
    assert "  scale - its driver declares no effect of connecting" in before
    # A driver that cannot be loaded here does not hold the reset back, and nothing is claimed for it.
    assert "  bath - what connecting does is not known: its driver could not be loaded here" in before


def test_estop_reset_when_nothing_is_engaged(
    demo: Path, capsys: pytest.CaptureFixture[str], terminal: Callable[[str], None]
) -> None:
    terminal("reset\n")
    code, out, _ = run(capsys, "estop", "reset", "--note", "just in case")
    assert code == 0 and "not engaged; there is nothing to reset" in out
    assert (
        not (demo.parent / ".labmux/audit.jsonl").exists()
        or "estop.reset" not in (demo.parent / ".labmux/audit.jsonl").read_text()
    )


def test_a_removed_latch_file_does_not_release_the_stop(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "estop", "engage", "spill")[0] == 0
    (demo.parent / ".labmux/estop.json").unlink()
    code, out, _ = run(capsys, "estop", "status")
    assert code == 0 and out.startswith("ENGAGED") and "latch file missing" in out
    code, _, err = run(capsys, "read", "balance")
    assert code == 1 and "not connected: the emergency stop is engaged" in err  # nothing is connected
    assert "THE EMERGENCY STOP IS ENGAGED" in err and "restored from the audit log" in err
    # One line names the devices that were held back, instead of one "out of service" line each.
    assert "out of service" not in err
    held = [line for line in err.splitlines() if line.startswith("not connected while the emergency stop")]
    assert len(held) == 1 and "balance" in held[0] and "heater_shaker" in held[0]
    assert "resetting the emergency stop connects them" in held[0]


@pytest.mark.anyio
async def test_estop_reset_while_another_process_holds_the_lab_without_a_console(
    demo: Path, terminal: Callable[[str], None]
) -> None:
    terminal("reset\n")
    lab = build_lab(demo)
    async with lab:
        code, _, err = await arun("estop", "reset", "--note", "x")
        assert code == 1 and "without a console" in err
        code, _, err = await arun("estop", "engage")
        assert code == 1 and "type ! in the chat" in err
        # 'labmux mcp' has no chat: its client's emergency_stop tool is the way there.
        assert "MCP client call the emergency_stop tool" in err


# -- audit -----------------------------------------------------------------------------------------


def test_audit_verify_and_tail(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "read", "balance")[0] == 0
    code, out, _ = run(capsys, "audit", "verify")
    assert code == 0 and "intact" in out
    code, out, _ = run(capsys, "audit", "tail", "-n", "2")
    assert code == 0 and len(out.strip().splitlines()) == 2 and "lab.stopped" in out
    code, out, _ = run(capsys, "audit", "tail", "-n", "2", "--json")
    records = [json.loads(line) for line in out.strip().splitlines()]
    assert [r["event"] for r in records] == ["lab.started", "lab.stopped"]
    log = demo.parent / ".labmux/audit.jsonl"
    lines = log.read_text().splitlines()
    record = json.loads(lines[1])
    record["lab"] = "somewhere else"
    lines[1] = json.dumps(record)
    log.write_text("\n".join(lines) + "\n")
    code, out, _ = run(capsys, "audit", "verify")
    assert code == 1 and "BROKEN at line 2" in out
    code, out, _ = run(capsys, "audit", "verify", "--file", str(log), "--json")
    assert code == 1 and json.loads(out)["line"] == 2
    code, _, err = run(capsys, "audit", "verify", "--file", "nope.jsonl")
    assert code == 1 and "there is no audit log" in err


def test_audit_verify_of_a_copy_can_be_given_its_anchor_file(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(3):
        assert run(capsys, "read", "balance")[0] == 0
    log = demo.parent / ".labmux/audit.jsonl"
    anchors = demo.parent / ".labmux/audit.anchors.jsonl"
    assert anchors.is_file()
    # A copy cut short at the end: only its anchors can tell.
    copy = demo.parent / "trunc.jsonl"
    copy.write_text("\n".join(log.read_text().splitlines()[:-2]) + "\n")
    code, out, _ = run(capsys, "audit", "verify", "--file", str(copy))
    assert code == 0 and "no anchor file (none at" in out and "--anchors" in out
    code, out, _ = run(capsys, "audit", "verify", "--file", str(copy), "--anchors", str(anchors))
    assert code == 1 and "BROKEN" in out, out
    code, out, _ = run(capsys, "audit", "verify", "--anchors", str(anchors))
    assert code == 0 and f"anchor(s) in {anchors}" in out
    code, _, err = run(capsys, "audit", "verify", "--file", str(copy), "--anchors", "nope.anchors.jsonl")
    assert code == 1 and "there is no anchor file at nope.anchors.jsonl" in err


@pytest.mark.anyio
async def test_audit_tail_follow_prints_new_records_until_stopped(demo: Path) -> None:
    assert (await arun("read", "balance"))[0] == 0
    stop = asyncio.Event()
    out = io.StringIO()
    task = asyncio.create_task(cli.amain(["audit", "tail", "-n", "0", "--follow"], stop=stop, stdout=out))
    await asyncio.sleep(0.05)
    assert out.getvalue() == ""  # what was there before is not printed
    # Records written from now on are.  On a busy computer the follower may not have reached the
    # end of the file yet when the first of them are written; those then count as old ones, so
    # the lab is used again until its records show up.
    with anyio.fail_after(30):
        while "lab.stopped" not in out.getvalue():
            assert (await arun("read", "balance"))[0] == 0
            for _ in range(50):
                if "lab.stopped" in out.getvalue():
                    break
                await asyncio.sleep(0.02)
    stop.set()
    assert await task == 0
    assert "lab.started" in out.getvalue()


# -- plugins and spec ------------------------------------------------------------------------------


def test_plugins_lists_every_group_and_survives_a_broken_plugin(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry.register("drivers", "test.broken_plugin", "no_such_module_anywhere:Driver")
    try:
        code, out, _ = run(capsys, "plugins", "--json")
        assert code == 0
        groups = json.loads(out)["groups"]
        assert set(groups) == {
            "capabilities",
            "drivers",
            "transports",
            "simulators",
            "safety_rules",
            "backends",
        }
        broken = next(p for p in groups["drivers"] if p["name"] == "test.broken_plugin")
        assert broken["ok"] is False and "no_such_module_anywhere" in broken["error"]
        balance = next(p for p in groups["drivers"] if p["name"] == "sim.balance")
        assert balance["ok"] is True and balance["origin"] == "labmux"
        code, out, _ = run(capsys, "plugins", "--group", "backends")
        assert code == 0 and "anthropic  (built in)" in out and "scripted" in out
        code, _, err = run(capsys, "plugins", "--group", "nonsense")
        assert code == 2 and "capabilities" in err
    finally:
        registry.unregister("drivers", "test.broken_plugin")


def _schemas(docs: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    for name, doc in docs.items():
        if name.startswith("capabilities/"):
            for command, spec in doc["commands"].items():
                yield f"{name}:{command}.params", spec["params"]
                yield f"{name}:{command}.result", spec["result"]
            for prop, spec in doc["properties"].items():
                yield f"{name}:{prop}", spec["schema"]
        elif name == "tools.json":
            for tool in doc["tools"]:
                yield f"tool {tool['name']}", tool["input_schema"]
        elif name.endswith(".schema.json"):
            yield name, doc


def test_spec_export_is_deterministic_and_every_schema_is_valid(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "spec", "--out", "a")[0] == 0
    assert run(capsys, "spec", "--out", "b")[0] == 0
    first = {p.relative_to(here / "a"): p.read_bytes() for p in (here / "a").rglob("*.json")}
    second = {p.relative_to(here / "b"): p.read_bytes() for p in (here / "b").rglob("*.json")}
    assert first == second
    index = json.loads((here / "a/index.json").read_text())
    assert index["spec_version"] == labmux.SPEC_VERSION
    assert len(index["capabilities"]) == 32
    assert sorted(p.as_posix() for p in first) == sorted(index["documents"])  # '/' on every platform
    code, out, _ = run(capsys, "spec", "--json")
    docs = json.loads(out)
    assert set(docs) == set(index["documents"])
    checked = 0
    for where, schema in _schemas(docs):
        if schema is None:
            continue
        validator = jsonschema.validators.validator_for(schema, default=jsonschema.Draft202012Validator)
        try:
            validator.check_schema(schema)
        except jsonschema.SchemaError as exc:  # pragma: no cover - the message is the point
            pytest.fail(f"{where}: {exc.message}")
        checked += 1
    assert checked > 100
    code, out, _ = run(capsys, "spec", "stirring")
    assert code == 0 and "command start_stirring [required" in out
    code, out, _ = run(capsys, "spec", "stirring", "--json")
    assert json.loads(out)["id"] == "stirring"
    code, out, _ = run(capsys, "spec")
    assert code == 0 and "32 capabilities" in out


# -- scaffolds (more in test_scaffold.py) ----------------------------------------------------------


def test_new_driver_and_new_capability(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "new-driver", "acme.bath", "--capability", "temperature_control", "--out", "x")
    assert code == 0
    assert "labmux check --driver" in out and (here / "x/acme-bath/pyproject.toml").is_file()
    code, _, err = run(capsys, "new-driver", "acme.bath", "--capability", "temperature_control", "--out", "x")
    assert code == 1 and "exists already" in err and "--force" in err
    code, _, err = run(capsys, "new-driver", "bath", "--capability", "temperature_control")
    assert code == 1 and "mylab.thermo_bath" in err
    code, _, err = run(capsys, "new-driver", "acme.bath2", "--capability", "stiring")
    assert code == 1 and "Did you mean 'stirring'" in err
    code, out, _ = run(capsys, "new-capability", "plasma_etching", "--out", "caps")
    assert code == 0 and (here / "caps/plasma_etching.py").is_file()


# -- errors ----------------------------------------------------------------------------------------


def test_debug_shows_the_traceback(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "devices")
    assert code == 1 and "Traceback" not in err
    code, _, err = run(capsys, "devices", "--debug")
    assert code == 1 and "Traceback" in err and "error: no lab configuration found" in err


def test_an_unexpected_exception_is_reported_as_a_bug(
    demo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(cli, "_build", broken)
    code, _, err = run(capsys, "devices")
    assert code == 1
    assert "error: unexpected RuntimeError: something nobody expected" in err
    assert "hint: This is a bug" in err and "Traceback" not in err


# -- mcp: a real subprocess ------------------------------------------------------------------------


def child_env(**extra: str) -> dict[str, str]:
    """A bare environment for a child process (no credentials) that imports the labmux under test.

    The tree under test is put first on PYTHONPATH: a packager's installed wheel, a worktree
    that shares a virtualenv, or a PYTHONPATH=src run must not have the child find another copy.
    """
    tree = str(Path(labmux.__file__).resolve().parents[1])
    path = os.pathsep.join(p for p in (tree, os.environ.get("PYTHONPATH", "")) if p)
    # Windows cannot start its network stack, which asyncio needs, without SYSTEMROOT (WinError
    # 10106); it names the Windows directory and holds no secret.  Elsewhere it is not set.
    system = {name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ}
    return {"PATH": os.environ.get("PATH", ""), "PYTHONUNBUFFERED": "1", "PYTHONPATH": path} | system | extra


def test_a_child_process_imports_the_labmux_under_test(here: Path) -> None:
    import subprocess

    done = subprocess.run(
        [sys.executable, "-c", "import labmux; print(labmux.__file__)"],
        env=child_env(),
        cwd=here,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert Path(done.stdout.strip()).resolve() == Path(labmux.__file__).resolve()


@pytest.mark.anyio
async def test_mcp_speaks_only_the_protocol_on_stdout(demo: Path) -> None:
    env = child_env(HOME=str(demo.parent))
    command = [sys.executable, "-m", "labmux", "mcp", "-c", str(demo), "--console", "0"]
    frames: list[dict[str, Any]] = []
    async with await anyio.open_process(command, env=env, cwd=demo.parent) as process:
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        lines = BufferedByteReceiveStream(process.stdout)

        async def exchange(request: dict[str, Any]) -> dict[str, Any]:
            assert process.stdin is not None
            await process.stdin.send(json.dumps(request).encode() + b"\n")
            while True:
                line = await lines.receive_until(b"\n", 1_000_000)
                frame = json.loads(line)  # anything on stdout that is not a frame fails here
                assert frame["jsonrpc"] == "2.0"
                frames.append(frame)
                if frame.get("id") == request.get("id"):
                    return dict(frame)

        with anyio.fail_after(60):
            hello = {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            }
            answer = await exchange({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello})
            assert answer["result"]["serverInfo"]["name"] == "labmux"
            await process.stdin.send(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            listed = await exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert len(listed["result"]["tools"]) == 11
            info = json.loads((demo.parent / ".labmux/console.json").read_text())
            status, session = await http("GET", f"{info['url']}/api/session", token=info["token"])
            assert status == 200 and session["lab"]["simulated"] is True
            await process.stdin.aclose()  # the client disconnects: the server ends by itself
            rest = b""
            with contextlib.suppress(anyio.EndOfStream):
                while True:
                    rest += await lines.receive(65536)
            errors = b""
            with contextlib.suppress(anyio.EndOfStream):
                while True:
                    errors += await process.stderr.receive(65536)
            assert await process.wait() == 0, errors.decode()
    assert rest == b""
    said = errors.decode()
    assert f"Operator console: {info['url']}/#token={info['token']}" in said
    assert not (demo.parent / ".labmux/console.json").exists()


# -- found in review -------------------------------------------------------------------------------


class _Typing:
    """A stdin the test types into while the command runs (``readline`` blocks like a terminal's)."""

    def __init__(self) -> None:
        read_fd, self._write_fd = os.pipe()
        self._reader = os.fdopen(read_fd, "r", encoding="utf-8")

    def readline(self) -> str:
        return self._reader.readline()

    def isatty(self) -> bool:
        return True

    def type(self, text: str) -> None:
        os.write(self._write_fd, text.encode())

    def close(self) -> None:
        os.close(self._write_fd)  # the reading thread sees the end of input and ends
        time.sleep(0.05)
        self._reader.close()


async def _printed(stream: io.StringIO, needle: str) -> None:
    with anyio.fail_after(20):
        while needle not in stream.getvalue():
            await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_ctrl_c_at_the_approval_prompt_of_call_refuses_and_asks_nothing_else(
    demo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It used to leave the request open and ask "Stop all devices now? [y/N]" - and the "yes" typed
    # to that question approved the command.
    typing = _Typing()
    monkeypatch.setattr(cli, "_terminal", lambda: True)
    monkeypatch.setattr(sys, "stdin", typing)
    stop = asyncio.Event()
    out, err = io.StringIO(), io.StringIO()
    task = asyncio.create_task(
        cli.amain(
            ["call", "heater_shaker", "set_temperature", "temperature_c=65"],
            stop=stop,
            stdout=out,
            stderr=err,
        )
    )
    try:
        await _printed(err, "approve? ")
        stop.set()  # Ctrl-C
        with anyio.fail_after(20):
            code = await task
        typing.type("yes\n")  # whatever is typed now answers nothing
    finally:
        typing.close()
    assert code == 130
    assert "was withdrawn before it ran. Nothing was sent." in err.getvalue()
    assert "Stop all devices now" not in err.getvalue() and "approved by" not in err.getvalue()
    events = [json.loads(line)["event"] for line in Path(".labmux/audit.jsonl").read_text().splitlines()]
    assert "approval.requested" in events
    assert "approval.granted" not in events and "command.started" not in events
    assert "estop.engaged" not in events


def test_call_with_wrong_parameters_points_at_describe(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=37C")
    assert code == 1 and "temperature_c = '37C' has the wrong type" in err
    assert "hint: 'labmux describe heater_shaker' lists the parameters of set_temperature" in err
    assert "details.schema" not in err


def test_a_state_directory_that_cannot_be_used_is_not_called_a_running_process(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # (another account's lab, a read-only directory; here: the lock file cannot be opened)
    (demo.parent / ".labmux" / "lab.lock").mkdir(parents=True)
    code, out, _ = run(capsys, "estop", "status")
    assert code == 0
    assert "operated by a running labmux process" not in out
    assert "could not be found out" in out and "cannot use the lab's state directory" in out
    code, out, _ = run(capsys, "estop", "status", "--json")
    assert code == 0 and json.loads(out)["process"]["operated"] is None
    code, out, err = run(capsys, "estop", "engage", "smoke")
    assert code == 1 and out == ""
    assert "nothing was changed" in err and "cannot use the lab's state directory" in err
    assert "without a console" not in err and "instruments' own stop or power switches" in err
    code, _, err = run(capsys, "console", "--print")
    assert code == 1 and "cannot use the lab's state directory" in err


def test_asking_about_a_lab_that_never_ran_creates_no_lock(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "estop", "status")
    assert code == 0 and "No labmux process operates this lab" in out
    assert not (demo.parent / ".labmux" / "lab.lock").exists()


def test_estop_engage_says_loudly_when_the_running_lab_does_not_answer(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from labmux.safety.lock import ProcessLock

    state = demo.parent / ".labmux"
    lock = ProcessLock(state / "lab.lock")  # a process operates the lab ...
    lock.acquire()
    try:
        (state / "console.json").write_text(  # ... but its console is gone (port 9: nobody listens)
            json.dumps({"url": "http://127.0.0.1:9", "token": "t" * 43, "pid": os.getpid(), "started_at": 0})
        )
        code, out, err = run(capsys, "--debug", "estop", "engage", "smoke")
    finally:
        lock.release()
    assert code == 1 and "engaged" not in out
    assert "THE EMERGENCY STOP WAS NOT ENGAGED" in err and "did not answer" in err
    assert "instruments' own stop or power switches" in err
    assert "t" * 43 not in err + out


@pytest.mark.anyio
async def test_estop_engage_reaches_the_running_lab_while_its_configuration_cannot_be_read(
    demo: Path,
) -> None:
    """An operator edits lab.yaml while the lab runs, saves a mistake, and then has to stop the lab."""
    good = demo.read_text()
    async with serving("serve", "--port", "0", "--no-chat") as (info, _, _):
        demo.write_text(good + "\n  broken: [\n")  # not YAML any more
        code, out, err = await arun("estop", "engage", "spill", "--operator", "kim")
        assert code == 0, out + err
        assert "could not be read" in err and "the stop goes to the labmux process" in err
        assert "running lab stopped its devices" in out and "accepted the stop" in out
        _, lab_status = await http("GET", f"{info['url']}/api/status", token=info["token"])
        assert lab_status["emergency_stop"]["engaged"] is True
        assert lab_status["emergency_stop"]["reason"] == "spill"
        # Only the stop is taken that way: a reset, or a look at the latch, needs the file.
        code, _, err = await arun("estop", "status")
        assert code == 1 and "not valid YAML" in err and "NOT ENGAGED" not in err


def test_estop_engage_says_loudly_when_it_cannot_tell_which_lab_to_stop(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No process runs from the state directory beside the file, and the file says nothing readable.
    demo.write_text("labmux: 1\nstate_dir: elsewhere\ndevices: {\n")
    code, out, err = run(capsys, "estop", "engage", "spill")
    assert code == 1 and out == ""
    assert "THE EMERGENCY STOP WAS NOT ENGAGED: the lab configuration could not be read" in err
    assert "EMERGENCY STOP button" in err and "instruments' own stop or power switches" in err
    assert not (demo.parent / ".labmux").exists() and not (demo.parent / "elsewhere").exists()
    # Without any configuration file there is nothing to stop either, and it says so the same way.
    demo.unlink()
    code, _, err = run(capsys, "estop", "engage", "spill")
    assert code == 1 and "THE EMERGENCY STOP WAS NOT ENGAGED" in err and "no lab configuration found" in err


def test_a_configuration_that_is_not_text_is_a_mistake_not_a_bug(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (here / "lab.yaml").write_bytes("name: Bench\n".encode("utf-16"))  # Notepad's "Unicode"
    for command in (["check"], ["devices"], ["estop", "status"]):
        code, _, err = run(capsys, *command)
        assert code == 1, command
        # The command line's words or the configuration loader's: both name the fix.
        assert "is not UTF-8 text" in err and re.search(r"hint: Save the file .*UTF-8", err), err
        assert "bug" not in err and "Traceback" not in err


def test_errors_reach_the_terminal_without_control_characters(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "--debug", "devices", "-c", "\x1b[2J\x1b]0;yes\x07nothere.yaml")
    assert code == 1 and "there is no lab configuration at" in err and "nothere.yaml" in err
    assert not any(ord(ch) < 32 and ch != "\n" for ch in out + err)


def test_a_job_ended_by_its_stop_is_reported_as_stopped_not_as_an_error() -> None:
    out, err = io.StringIO(), io.StringIO()
    shown = cli._Io(out=out, err=err, stop=asyncio.Event())
    error = {"code": "stopped", "message": "hs_1.start_shaking was stopped by stop_shaking (job job-2)"}
    cli._print_job(shown, {"job_id": "job-2", "status": "cancelled", "error": error, "started": True})
    assert out.getvalue().splitlines()[:2] == [
        "job-2 cancelled",
        "stopped: hs_1.start_shaking was stopped by stop_shaking (job job-2)",
    ]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_a_state_directory_others_can_write_is_reported_once(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = demo.parent / "fresh" / ".labmux"
    cli._write_console_file(fresh, "http://127.0.0.1:1", "t" * 40)
    # Created private, the missing parent included, whatever the umask.
    assert stat.S_IMODE(fresh.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(fresh.parent.stat().st_mode) & 0o077 == 0
    assert capsys.readouterr().err == ""
    shared = demo.parent / ".labmux"
    shared.mkdir()
    shared.chmod(0o775)
    cli._write_console_file(shared, "http://127.0.0.1:1", "t" * 40)
    assert capsys.readouterr().err == ""  # the lab says it when it starts (below), once
    assert stat.S_IMODE((shared / "console.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(shared.stat().st_mode) == 0o775  # an existing directory is left as it is
    code, _, err = run(capsys, "read", "balance")
    assert code == 0
    assert err.count("can be written by others") == 1 and "chmod 700" in err


# -- the final review: connecting, the emergency stop, what is shown ---------------------------------


def test_check_connect_while_the_stop_is_engaged_connects_nothing_and_says_so(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "estop", "engage", "spill")[0] == 0
    code, out, err = run(capsys, "check", "--connect")
    assert code == 1, out + err
    assert (
        "balance [simulated, sim.balance]: not connected: the emergency stop is engaged (reset it to connect)"
    ) in out
    assert "weight_g = " not in out and "Not ready" in out
    assert "not connected while the emergency stop" not in err  # the report says it, once per device
    assert "THE EMERGENCY STOP IS ENGAGED" in err


@pytest.mark.anyio
async def test_the_connect_confirmation_shows_what_connecting_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    monkeypatch.setattr(cli, "_terminal", lambda: False)
    shown = cli._Io(io.StringIO(), io.StringIO(), asyncio.Event())
    ns = argparse.Namespace(yes=False)
    with pytest.raises(ConfigurationError) as caught:
        await cli._confirm_real(shown, ns, {"robot": "homes all axes", "balance": ""})
    text = caught.value.message
    assert text.startswith("--connect would connect to 2 real instrument(s) (robot, balance)")
    assert "Connecting also acts on some of them: robot - homes all axes." in text
    assert "Nothing that acts is sent" not in text and "balance -" not in text
    with pytest.raises(ConfigurationError) as caught:
        await cli._confirm_real(shown, ns, {"balance": ""})
    assert (
        "None of their drivers declares that connecting does more (connect_effects)" in caught.value.message
    )
    await cli._confirm_real(shown, argparse.Namespace(yes=True), {"robot": "homes all axes"})  # --yes


def test_check_connect_takes_the_effects_from_the_driver_class(
    here: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from labmux.drivers.mettler import MtSicsBalance

    monkeypatch.setattr(MtSicsBalance, "connect_effects", "sends SI first")
    (here / "lab.yaml").write_text(
        "devices:\n  balance_1:\n    driver: mettler.sics_balance\n"
        "    transport: {type: tcp, host: 127.0.0.1, port: 9}\n"
    )
    for argv in (["check", "--connect"], ["check", "--driver", "mettler.sics_balance", "--connect"]):
        code, _, err = run(capsys, *argv)
        assert code == 1 and "Connecting also acts on some of them: balance_1 - sends SI first." in err
        assert "Nothing that acts" not in err


def test_a_simulation_is_shown_as_mature_as_the_driver_it_stands_in_for(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "devices", "-c", str(EXAMPLES / "mixed_lab.yaml"))
    assert code == 0
    lines = {line.split()[0]: line for line in out.splitlines() if "[" in line}
    # A generic twin and an emulator of an experimental driver read alike: experimental.
    assert lines["stirrer"].endswith("[simulated by a generic twin, experimental driver]")
    assert lines["cell_supply"].endswith("[simulated by a generic twin, experimental driver]")
    assert lines["balance"].endswith("[simulated by its emulator, experimental driver]")
    assert lines["centrifuge"].endswith("[simulated]")
    code, out, _ = run(capsys, "describe", "-c", str(EXAMPLES / "mixed_lab.yaml"), "stirrer")
    assert code == 0 and out.splitlines()[0].endswith("[simulated by a generic twin, experimental driver]")
    code, out, _ = run(capsys, "devices", "--json", "-c", str(EXAMPLES / "mixed_lab.yaml"))
    rows = {row["id"]: row for row in json.loads(out)["devices"]}
    assert rows["stirrer"]["stands_in_for"] == {
        "driver": "namur.hotplate_stirrer",
        "maturity": "experimental",
        "by": "twin",
    }


def test_check_reports_mistakes_in_the_agent_section(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = demo.read_text()
    demo.write_text(text + "agent:\n  limits: {max_turns: 2}\n  options: {efort: high}\n")
    code, out, _ = run(capsys, "check")
    assert code == 1, out
    assert "PROBLEMS in the agent section" in out and "valid." not in out
    assert "error: agent.limits: there is no limit 'max_turns'" in out
    assert "does not accept these settings" in out and "efort" in out
    code, out, _ = run(capsys, "check", "--json")
    report = json.loads(out)
    assert report["ok"] is False and len(report["agent_problems"]) == 2
    demo.write_text(
        text
        + "agent:\n  backend: scripted\n  options: {steps: ['hi']}\n  limits: {max_tool_calls_per_turn: 3}\n"
    )
    code, out, _ = run(capsys, "check")
    assert code == 0 and "valid." in out


def test_describe_lists_each_choice_once_and_only_reachable_escalations(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "describe", "liquid_handler")
    assert code == 0
    slots = [line for line in out.splitlines() if line.strip().startswith("slot: one of")]
    assert slots and all(line.count("one of") == 1 for line in slots)
    code, out, _ = run(capsys, "describe", "heater_shaker")
    assert code == 0 and "temperature_c: number [degC], 30 to 70 degC" in out
    assert "above 60 degC" in out  # within the narrowed range: shown
    assert "above 150 degC" not in out and "below -20 degC" not in out  # out of its reach: left out


def test_call_keeps_the_hint_of_a_refusal_that_is_not_about_the_schema(
    demo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(
        capsys,
        "call",
        "liquid_handler",
        "transfer",
        'source_slot="3"',
        'source_wells=["A2"]',
        'dest_slot="4"',
        'dest_wells=["A1"]',
        "volume_ul=100",
        "--dry-run",
    )
    assert code == 1 and "nothing is declared in slot '3'" in err
    assert "hint: Declare the labware with load_labware first" in err and "labmux describe" not in err
    code, _, err = run(capsys, "call", "heater_shaker", "set_temperature", "temperature_c=650")
    assert code == 1 and "hint: 'labmux describe heater_shaker' lists the parameters" in err


def test_check_does_not_say_a_driver_without_simulator_cannot_run_where_its_twin_and_checks_do(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (here / "lab.yaml").write_text(
        "labmux: 1\ndevices:\n  stirrer:\n    driver: namur.hotplate_stirrer\n"
        "    transport: {type: serial, port: /dev/ttyUSB0}\n    simulate: true\n"
    )
    code, out, _ = run(capsys, "check")
    assert code == 0, out
    assert "nothing could be run without the instrument" not in out
    assert "generic twin" in out and "ok checks[0]" in out
    code, out, _ = run(capsys, "devices")
    assert "[simulated by a generic twin, experimental driver]" in out


def test_call_on_an_instrument_that_could_not_be_connected_tells_the_operator_what_to_do(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket

    with socket.socket() as probe:  # a real instrument that is switched off: nothing listens
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (here / "lab.yaml").write_text(
        "safety: {connect_timeout_s: 2}\ndevices:\n  balance_1:\n    driver: mettler.sics_balance\n"
        f"    transport: {{type: tcp, host: 127.0.0.1, port: {port}}}\n"
    )
    code, _, err = run(capsys, "call", "balance_1", "tare")
    assert code == 1 and "must be reconnected by an operator" in err
    hint = next(line for line in err.splitlines() if line.startswith("hint: "))
    assert "run the command again: each 'labmux call' connects the instruments anew" in hint
    assert "until an operator has checked it and reconnected it" not in hint


def test_a_device_stop_after_a_cancelled_job_says_accepted_not_at_rest() -> None:
    out, err = io.StringIO(), io.StringIO()
    shown = cli._Io(out=out, err=err, stop=asyncio.Event())
    error = {
        "code": "cancelled",
        "message": "job-3 was cancelled",
        "details": {"device_stop": {"device_id": "centrifuge", "outcome": "stopped"}},
    }
    cli._print_job(shown, {"job_id": "job-3", "status": "cancelled", "error": error, "started": True})
    assert "device centrifuge: accepted the stop" in out.getvalue()
    assert "device centrifuge: stopped" not in out.getvalue()


def test_commands_that_only_look_show_the_devices_that_could_be_built(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (here / "lab.yaml").write_text(
        "labmux: 1\ndevices:\n  good: {driver: sim.balance}\n  broken: {driver: acme.not_installed}\n"
    )
    code, out, err = run(capsys, "devices")
    assert code == 0, err
    assert "good  good  [simulated]" in out
    assert "broken  broken  [CANNOT BE BUILT, out of service]" in out
    assert "unknown driver 'acme.not_installed'" in out and "could not be built" in err
    code, out, _ = run(capsys, "devices", "--json")
    rows = {row["id"]: row for row in json.loads(out)["devices"]}
    assert "cannot_be_built" not in rows["good"] and "acme.not_installed" in rows["broken"]["cannot_be_built"]
    code, out, _ = run(capsys, "describe", "good")
    assert code == 0 and "weighing" in out
    code, _, err = run(capsys, "describe", "broken")
    assert code == 1 and "device 'broken' could not be built" in err and "labmux devices" in err
    # A command that starts the lab does not start without a device it was told to have.
    code, _, err = run(capsys, "read", "good")
    assert code == 1 and "acme.not_installed" in err


# -- the public address (--public-url, server.public_url): a forwarding proxy such as Codespaces ----------

PUBLIC = "https://fluffy-space-guide-8765.app.github.dev"


@pytest.mark.anyio
async def test_serve_with_a_public_url_shows_that_link_and_warns(demo: Path) -> None:
    async with serving("serve", "--port", "0", "--no-chat", "--public-url", PUBLIC + "/") as (info, _, err):
        said = err.getvalue()
        assert info["public_url"] == PUBLIC
        assert info["url"].startswith("http://127.0.0.1:")  # labmux estop still talks to the socket
        assert f"Operator console: {PUBLIC}/#token=" in said
        assert f"WARNING: the console also answers under the public address {PUBLIC}." in said
        assert "operates the lab" in said and "TLS is the business of the proxy" in said
        # Started a second time (the Codespaces start script), the link of the running console.
        code, out, _ = await arun("console", "--print")
        assert code == 0 and out.strip().startswith(f"{PUBLIC}/#token=")
        # The console still answers on this computer.
        status, _ = await http("GET", f"{info['url']}/api/status", token=info["token"])
        assert status == 200


@pytest.mark.anyio
async def test_the_public_url_comes_from_the_configuration_and_the_flag_wins(demo: Path) -> None:
    text = demo.read_text()
    configured = "https://configured-8765.app.github.dev"
    assert "\nserver:" not in text  # the template has no server section of its own
    demo.write_text(text.rstrip("\n") + f"\nserver:\n  public_url: {configured}\n")
    async with serving("serve", "--port", "0", "--no-chat") as (info, _, err):
        assert info["public_url"] == configured
        assert f"{configured}/#token=" in err.getvalue()
    async with serving("serve", "--port", "0", "--no-chat", "--public-url", PUBLIC) as (info, _, _):
        assert info["public_url"] == PUBLIC


@pytest.mark.parametrize(
    "url", ["fluffy-8765.app.github.dev", "https://x.example/console", "https://user:pw@x.example"]
)
def test_a_public_url_that_is_not_a_plain_address_is_refused(
    demo: Path, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    code, _, err = run(capsys, "serve", "--port", "0", "--no-chat", "--public-url", url)
    assert code == 1
    assert "public URL" in err and "https://my-codespace-8765.app.github.dev" in err
    assert "pw@" not in err
    assert not (demo.parent / ".labmux" / "audit.jsonl").exists()  # the lab was not even started


def test_server_public_url_in_the_configuration_is_checked() -> None:
    from labmux.config import ServerConfig

    assert ServerConfig(public_url=PUBLIC + "/").public_url == PUBLIC
    assert ServerConfig().public_url is None
    with pytest.raises(ValueError, match="path, query or fragment"):
        ServerConfig(public_url="https://x.example/console")
