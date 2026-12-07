"""The operator console: labmux's own web page, and the server behind it.

The console is the one surface that belongs to the *operator* - the person
responsible for the lab - and that a model cannot write to.  Whatever front
end a request came through (the browser chat, an MCP client, a protocol run),
this is where a person sees it, approves or refuses it, stops things, and
resets the emergency stop.  The process that owns the lab hosts it::

    from labmux import Lab, Toolset
    from labmux.web import create_app, create_token, default_allowed_hosts, run_console

    async with Lab.from_config("lab.yaml") as lab:
        token = create_token()
        app = create_app(
            lab, Toolset(lab), operator_token=token, allowed_hosts=default_allowed_hosts("127.0.0.1", 8765)
        )
        await run_console(app, port=8765, ready=lambda info: print(info.sign_in_url(token)))

The pieces: :mod:`~labmux.web.security` is the gate every request passes
(read its docstring before changing anything here), :mod:`~labmux.web.app`
the JSON API - its docstring is the reference the page is written against -,
:mod:`~labmux.web.presence` decides when somebody counts as watching,
:mod:`~labmux.web.chats` holds the browser chats, :mod:`~labmux.web.server`
runs it all under uvicorn, and ``static/`` is the page.

Starlette and uvicorn are optional (``pip install 'labmux[web]'``): this
package imports without them, and :func:`create_app` and :func:`run_console`
say what to install.
"""

from __future__ import annotations

from labmux.web.app import Console, create_app
from labmux.web.security import create_token
from labmux.web.server import ConsoleInfo, ConsoleServer, default_allowed_hosts, run_console

__all__ = [
    "Console",
    "ConsoleInfo",
    "ConsoleServer",
    "create_app",
    "create_token",
    "default_allowed_hosts",
    "run_console",
]
