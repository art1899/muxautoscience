"""Serve a folder the way the viewer of a published page serves an artifact's files, as far as a page can tell.

    python examples/browser/tools/viewer_like_server.py SITE PORT [--plain]

* The response headers carry the content security policy the viewer sets (read from the real viewer with the
  artifact emulator on 2026-12-07): scripts from the page's own address and a few script hosts, connections only
  to the page's own address and blob: URLs.
* Only the kinds of file the viewer serves get an answer; any other (an archive, a .bin, ...) gets 415.

``--plain`` (``serve(..., plain=True)``): an ordinary static website instead, as GitHub Pages serves the web
build - no content security policy, every kind of file.
"""

from __future__ import annotations

import http.server
import socketserver
import sys
from pathlib import Path
from typing import Any

CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob: https://cdnjs.cloudflare.com "
    "https://cdn.jsdelivr.net/pyodide/ https://cdn.jsdelivr.net/gh/python-visualization/ https://cdn.jsdelivr.net/npm/ "
    "https://cdn.tailwindcss.com https://code.jquery.com https://unpkg.com https://cdn.plot.ly; style-src 'self' "
    "'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com https://cdn.jsdelivr.net/npm/ "
    "https://unpkg.com; img-src 'self' data: blob:; font-src 'self' data: blob: https://fonts.gstatic.com "
    "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net/npm/ https://unpkg.com "
    "https://fonts.frame.claudeusercontent.com; media-src 'self' data: blob:; connect-src 'self' blob: "
    "https://fonts.googleapis.com https://fonts.gstatic.com; worker-src 'self' blob:; form-action 'self'; "
    "frame-src 'self' blob: data:; object-src 'none'; base-uri 'self'"
)
SERVED = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".wasm": "application/wasm",
}


class Handler(http.server.SimpleHTTPRequestHandler):
    """Answers as the viewer does: its content security policy, only the kinds of file it serves."""

    plain = False

    def send_head(self) -> Any:
        path = Path(self.translate_path(self.path))
        if path.is_dir():
            path = path / "index.html"
        if not self.plain and path.is_file() and path.suffix.lower() not in SERVED:
            self.send_error(415, "Unsupported Media Type")
            return None
        return super().send_head()

    def guess_type(self, path: Any) -> str:
        known = SERVED.get(Path(str(path)).suffix.lower())
        if known is None and self.plain:
            return super().guess_type(path)
        return known or "application/octet-stream"

    def end_headers(self) -> None:
        if not self.plain:
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "private, no-cache, no-transform")
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


class PlainHandler(Handler):
    """Answers as an ordinary static website does: no policy, every kind of file."""

    plain = True


class Server(socketserver.ThreadingTCPServer):
    """A server that answers each request in a thread of its own."""

    allow_reuse_address = True
    daemon_threads = True


def serve(site: Path, port: int, *, plain: bool = False) -> Server:
    """A server for ``site`` on 127.0.0.1 (``port`` 0: any free port); viewer-like unless ``plain``."""
    kind = PlainHandler if plain else Handler
    handler = lambda *args, **kwargs: kind(*args, directory=str(site), **kwargs)  # noqa: E731
    return Server(("127.0.0.1", port), handler)


if __name__ == "__main__":
    server = serve(Path(sys.argv[1]).resolve(), int(sys.argv[2]), plain="--plain" in sys.argv[3:])
    print(f"serving on http://127.0.0.1:{server.server_address[1]}/", flush=True)
    server.serve_forever()
