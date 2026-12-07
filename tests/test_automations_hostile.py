"""Saved automations against a hostile file system, hostile names and the wrong credentials.

A saved file can be edited by hand into anything; a name can come from any
HTTP client.  These tests check that neither becomes a way around the store's
directory, a hang, a crash, or a way into the console with the MCP client's token.
"""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote

import pytest

from labmux.automations import AutomationStore, check_name
from labmux.errors import ConfigurationError, InvalidParametersError

STEPS = [{"wait_s": 1}]

_LAUGHS = (
    "a: &a [1, 1, 1, 1, 1, 1, 1, 1, 1]\n"
    + "".join(
        f"{c}: &{c} [*{p}, *{p}, *{p}, *{p}, *{p}, *{p}, *{p}, *{p}, *{p}]\n"
        for p, c in zip("abcdefgh", "bcdefghi", strict=True)
    )
    + "steps:\n- {device: d, command: c, params: {x: *i}}\n"
)


@pytest.mark.parametrize("name", ["plate\n", "a\nb", "x\r", "\nx"])
def test_a_name_with_a_line_break_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(InvalidParametersError):
        check_name(name)
    with pytest.raises(InvalidParametersError):
        AutomationStore(tmp_path).save(name, STEPS)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (_LAUGHS, "aliases"),  # a billion laughs: must not expand
        ("steps: &s\n- {device: d, command: c, params: {x: *s}}\n", "aliases"),  # a loop
        ("p: &p {wait_s: 1}\nsteps: [*p]\n", "aliases"),
        ("steps:\n- {device: d, command: c, params: {x: " + "[" * 5000 + "]" * 5000 + "}}\n", "nested"),
        ("steps: [{wait_s: 1}]\nsteps: [{wait_s: 2}]\n", "appears twice"),
    ],
)
def test_a_hostile_file_is_refused_quickly_and_without_a_crash(
    tmp_path: Path, content: str, why: str
) -> None:
    store = AutomationStore(tmp_path)
    (tmp_path / "evil.yaml").write_text(content)
    started = time.monotonic()
    with pytest.raises(ConfigurationError) as refused:
        store.load("evil")
    assert why in refused.value.message and refused.value.hint
    (listed,) = store.list()
    assert listed["name"] == "evil" and why in listed["error"]
    assert time.monotonic() - started < 5


def test_what_is_saved_loads_again(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    shared = {"volume_ul": 50}
    steps = [{"device": "p", "command": "aspirate", "params": shared}] * 3
    store.save("same-params", steps)
    assert "&" not in (tmp_path / "same-params.yaml").read_text()
    assert len(store.load("same-params")["steps"]) == 3


@pytest.fixture
def initialised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``labmux init`` in an empty working directory; returns the directory."""
    from labmux import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LABMUX_CONFIG", raising=False)
    assert cli.main(["init"]) == 0
    return tmp_path


@pytest.mark.anyio
async def test_the_routes_refuse_the_mcp_client_token_and_bad_names(initialised: Path) -> None:
    from labmux import cli
    from test_cli import http, serving

    tmp_path = initialised
    async with serving("serve", "--port", "0", "--no-chat", "--mcp") as (info, _out, _err):
        url, token = info["url"], info["token"]
        client = (tmp_path / ".labmux" / cli.CLIENT_TOKEN_FILE).read_text().strip()
        assert client and client != token
        for method, path, body in [
            ("GET", "/api/automations", None),
            ("GET", "/api/automations/x", None),
            ("POST", "/api/automations", {"name": "x", "job_id": "job-00000000"}),
            ("DELETE", "/api/automations/x", {}),
        ]:
            for who in (client, None):
                status, _ = await http(method, url + path, token=who, body=body)
                assert status == 401, (method, path, who is None)
        for name in ["..", "../lab", "/etc/passwd", "UPPER", "x" * 300, "a/b", "plate\n"]:
            for method in ("GET", "DELETE"):
                status, _ = await http(
                    method, f"{url}/api/automations/{quote(name, safe='')}", token=token, body={}
                )
                assert status in (400, 404), (method, name, status)
            status, _ = await http(
                "POST", f"{url}/api/automations", token=token, body={"name": name, "job_id": "job-x"}
            )
            assert status in (400, 404), (name, status)
    assert not (tmp_path / "automations").exists() or not any((tmp_path / "automations").iterdir())
    assert (tmp_path / "lab.yaml").is_file()
