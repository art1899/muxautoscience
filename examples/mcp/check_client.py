"""Connect to labmux the way an MCP client does, and print what the client is offered.

Use it to check a setup before you hand it to Claude Code or Claude Desktop:
it starts ``labmux mcp`` (stdio) or connects to ``labmux serve --mcp`` (HTTP)
with the MCP Python SDK, lists the tools with their annotations and reads the
lab's status once.  It changes nothing in the lab and needs no model and no
credentials of any model provider.

    python check_client.py stdio /path/to/lab.yaml
    python check_client.py http http://127.0.0.1:8765/mcp /path/to/.labmux/mcp-client-token

Needs the ``mcp`` extra (``pip install '.[mcp]'`` in a checkout of labmux;
the HTTP form also uses ``httpx2``, which the MCP SDK brings along).
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp import Client

__all__ = ["check", "main", "over_http", "over_stdio"]

USAGE = "usage: check_client.py stdio LAB_YAML [LABMUX_PROGRAM]\n       check_client.py http URL TOKEN_FILE"


def main(argv: list[str]) -> int:
    """Parse ``argv``, read what has to be read from disk, then connect."""
    try:
        if len(argv) in (2, 3) and argv[0] == "stdio":
            program = argv[2] if len(argv) == 3 else (shutil.which("labmux") or "labmux")
            config = str(Path(argv[1]).resolve())
            return anyio.run(over_stdio, program, config)
        if len(argv) == 3 and argv[0] == "http":
            token = Path(argv[2]).read_text(encoding="ascii").strip()
            return anyio.run(over_http, argv[1], token)
    except Exception as exc:  # a wrong token, a server that is not running, a missing file
        print(f"check failed: {_innermost(exc)}", file=sys.stderr)
        return 1
    print(USAGE, file=sys.stderr)
    return 2


def _innermost(exc: BaseException) -> str:
    """The first real error inside the exception groups the SDK's task groups wrap it in."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"


async def over_stdio(program: str, config: str) -> int:
    """Start ``program mcp -c config`` as a client would, and check it."""
    from mcp.client.stdio import StdioServerParameters, stdio_client

    return await check(stdio_client(StdioServerParameters(command=program, args=["mcp", "-c", config])))


async def over_http(url: str, token: str) -> int:
    """Connect to a running ``labmux serve --mcp`` with the client token, and check it."""
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        return await check(streamable_http_client(url, http_client=http))


async def check(transport: Any) -> int:
    """Connect through ``transport``, print what is offered, read the lab's status once."""
    async with Client(transport) as client:
        info = client.server_info
        print(f"server: {info.name if info else '?'} {info.version if info else ''}")
        print(f"protocol: {client.protocol_version}")
        instructions = client.instructions or ""
        first = instructions.splitlines()[0] if instructions else ""
        print(f"instructions: {len(instructions)} characters, beginning: {first[:60]}...")
        tools = (await client.list_tools()).tools
        print(f"tools ({len(tools)}):")
        for tool in tools:
            hints = tool.annotations
            flags = [
                name
                for name, value in (
                    ("read-only", hints.read_only_hint if hints else None),
                    ("destructive", hints.destructive_hint if hints else None),
                    ("idempotent", hints.idempotent_hint if hints else None),
                )
                if value
            ]
            print(f"  {tool.name:16} {', '.join(flags)}")
        status = await client.call_tool("get_lab_status", {})
        data = status.structured_content or {}
        stop = data.get("emergency_stop", {})
        devices = data.get("devices", {})
        print(
            f"lab: {data.get('lab')}; emergency stop engaged: {stop.get('engaged')}; devices: {len(devices)}"
        )
        if status.is_error:
            print(json.dumps(data, indent=2))
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
