"""Transports: how drivers reach their instruments.

The base classes and the emulated transports are importable from here; they
need no optional dependency.  The transports for real connections are looked
up by name through :mod:`labmux.registry` (``tcp``, ``serial``, ``visa``,
``http``) and live in their own modules, so that pyserial, PyVISA or httpx2
are needed only by the labs that use them.
"""

from labmux.transports.base import BaseTransport, StreamTransport
from labmux.transports.emulated import EmulatedTransport, Emulator, LineEmulator, ScriptedEmulator
from labmux.transports.http import (
    BaseHttpTransport,
    EmulatedHttpTransport,
    HttpHandler,
    HttpHeaders,
    HttpRequest,
    HttpResponse,
)

__all__ = [
    "BaseHttpTransport",
    "BaseTransport",
    "EmulatedHttpTransport",
    "EmulatedTransport",
    "Emulator",
    "HttpHandler",
    "HttpHeaders",
    "HttpRequest",
    "HttpResponse",
    "LineEmulator",
    "ScriptedEmulator",
    "StreamTransport",
]
