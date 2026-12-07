"""HTTP transport: instruments and lab services with a REST / JSON API.

Liquid-handling robots, plate readers behind a vendor gateway and small lab
services speak HTTP instead of a byte stream.  Drivers for them get a
:class:`BaseHttpTransport` and call :meth:`~BaseHttpTransport.request` (or the
``get`` / ``post`` / ... shorthands); the transport turns everything that can
go wrong into the labmux error taxonomy, so that a driver never sees an
``httpx2`` exception and a language model always gets a hint:

* a status the driver did not expect becomes
  :class:`~labmux.errors.DeviceError` with the status as ``device_code`` and a
  short, printable excerpt of the body;
* no answer in time becomes :class:`~labmux.errors.CommandTimeoutError`.  The
  time limit covers the whole exchange - connecting, sending, the response
  headers *and* the body - because an instrument that trickles its reply one
  byte at a time must not hold a driver forever;
* a failed or dropped connection becomes :class:`~labmux.errors.CommunicationError`
  and marks the transport as lost: every later request fails at once with the
  same explanation until the transport is closed and opened again.  HTTP
  clients normally reconnect silently, but an instrument that rebooted has lost
  its settings, so the driver's ``on_connect`` has to run again and the Lab
  reconnects devices explicitly.

Two implementations share all of this code: :class:`HttpTransport` talks to a
real server through httpx2, and :class:`EmulatedHttpTransport` hands every
request to a Python function, which is how a driver's ``simulator()`` emulates
its instrument's REST API without sockets.

Late replies cannot poison the next exchange: a request that times out or is
cancelled takes its connection down with it (httpx2 closes a connection whose
response was not read to the end), so a reply that arrives later lands on a
closed socket.  A kept-alive connection is also given up when the instrument
sent anything beyond the response it was asked for - a second response, or a
body longer than announced - because those bytes would otherwise be read as
the answer to the next request; :class:`HttpTransport` has the details.
Exchanges are serialised per transport, because the HTTP servers inside
instruments are small and stateful.

Secrets: the token is sent only to the origin of ``base_url``.  Paths that name
another origin are refused before anything is sent, redirects to another
origin are refused before they are followed, and the token never appears in
``describe()``, ``repr()``, error messages or logs.

httpx2 is an optional dependency (``pip install 'labmux[http]'``) and is
imported only when an :class:`HttpTransport` is built; the emulator does not
need it.  None of this has been run against real instruments.
"""

from __future__ import annotations

import asyncio
import contextlib
import http
import inspect
import json as jsonlib
import logging
import math
import os
import re
import ssl
from abc import abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
    LabmuxError,
)
from labmux.transports.base import BaseTransport

__all__ = [
    "BaseHttpTransport",
    "EmulatedHttpTransport",
    "HttpHandler",
    "HttpHeaders",
    "HttpRequest",
    "HttpResponse",
    "HttpTransport",
]

_log = logging.getLogger(__name__)

#: Characters of the body shown in an error message.
_EXCERPT_CHARS = 200
#: Characters of the path shown in an error message.
_PATH_CHARS = 200
#: How long ``close()`` waits for httpx2 to shut its connections.
_CLOSE_WAIT_S = 2.0
#: How long an idle keep-alive connection is kept.  Instrument servers drop idle
#: connections early, and a request racing such a drop fails, so keep this short.
_KEEPALIVE_EXPIRY_S = 2.0
#: Redirects followed for one request (with ``follow_redirects``).
_MAX_REDIRECTS = 5
_TOKEN_CHARS = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SECRET_HEADER = re.compile(r"auth|token|key|secret|pass|cookie|session", re.IGNORECASE)
_DEFAULT_PORTS = {"http": 80, "https": 443}

_LOST_HINT = (
    "The instrument or its service was switched off, rebooted or unplugged, or the network dropped "
    "out. Check power, cabling and that the service is running, then reconnect the device; a rebooted "
    "instrument has lost its settings."
)
_UNREACHABLE_HINT = (
    "Nothing accepted the connection. Check that the instrument (or its gateway service) is powered "
    "and running, that base_url has the right host, port and scheme (http or https), and that no "
    "firewall is in the way."
)
_TLS_HINT = (
    "The TLS handshake failed. Instruments usually have self-signed certificates: point verify_tls at "
    "the instrument's CA certificate file, or use http:// if the instrument offers it. Set verify_tls: "
    "false only on an isolated lab network."
)
_TIMEOUT_HINT = (
    "Check that the instrument is powered and its service running; if it is busy with a long "
    "operation, pass a longer timeout_s for this request or poll its status instead."
)
_CLOSED_HINT = "Another task closed or disconnected this device; reconnect it before using it again."
_LOOP_HINT = (
    "A transport belongs to the event loop it was opened in. Do all work with a lab inside one event "
    "loop (a single asyncio.run call) and close its devices before that loop ends."
)
_SURPLUS_HINT = (
    "The instrument's web server sent more than one response, or a longer body than it announced, so "
    "it is not certain which data answers this request. Retry it; if this keeps happening, set "
    "keep_alive: false in the transport settings."
)


def _httpx2() -> Any:
    """Import httpx2 on first use: it is an optional dependency."""
    try:
        import httpx2
    except ImportError as exc:
        raise ConfigurationError(
            "the http transport needs the httpx2 package, which is not installed",
            hint="Install it with: pip install 'labmux[http]'",
        ) from exc
    return httpx2


# -- small helpers -----------------------------------------------------------


_TRUE_WORDS = frozenset({"true", "yes", "on", "1"})
_FALSE_WORDS = frozenset({"false", "no", "off", "0"})


def _shown(value: object, limit: int = 80) -> str:
    """``repr(value)`` for a message, cut when the value is of absurd size."""
    try:
        text = repr(value)
    except Exception:  # a whole number too long for Python to print, or a broken __repr__
        text = f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _number(value: object, *, text_too: bool) -> float:
    """``value`` as a float, or NaN if it is not a number (booleans are not)."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return math.nan
    if isinstance(value, str) and not text_too:
        return math.nan
    try:
        return float(value)
    except (ValueError, OverflowError):  # text that is not a number; an integer too large for a float
        return math.nan


def _positive(
    where: str, setting: str, value: object, error: type[LabmuxError] = ConfigurationError
) -> float:
    """A positive, finite number of seconds.

    In the configuration a number may also come as text (``${NAME}`` substitution
    and YAML's reading of ``5e-1`` deliver strings); a driver must pass a number.
    """
    number = _number(value, text_too=error is ConfigurationError)
    if not math.isfinite(number) or number <= 0:
        raise error(
            f"{where}: {setting} must be a positive number of seconds, not {_shown(value)}",
            hint=f"For example {setting}: 10.0",
        )
    return number


def _boolean_word(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in _TRUE_WORDS | _FALSE_WORDS:
        return value.strip().lower() in _TRUE_WORDS
    return None


def _flag(where: str, setting: str, value: object) -> bool:
    flag = _boolean_word(value)
    if flag is None:
        raise ConfigurationError(
            f"{where}: {setting} must be true or false, not {_shown(value)}",
            hint=f"For example {setting}: true",
        )
    return flag


def _whole(where: str, setting: str, value: object, example: str) -> int:
    number: int | None = None
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    elif isinstance(value, str):
        with contextlib.suppress(ValueError):
            number = int(value)
    if number is None or number <= 0:
        raise ConfigurationError(
            f"{where}: {setting} must be a positive whole number, not {_shown(value)}",
            hint=f"For example {setting}: {example}",
        )
    return number


def _header_name(where: str, name: object, error: type[LabmuxError]) -> str:
    if not isinstance(name, str) or not _TOKEN_CHARS.match(name):
        raise error(
            f"{where}: {_shown(name)} is not a valid HTTP header name",
            hint="Header names are letters, digits and '-', for example X-Api-Key.",
        )
    return name


def _header_value(where: str, name: str, value: object, error: type[LabmuxError]) -> str:
    # The value itself is never echoed: it may be a secret.
    if not isinstance(value, str) or not all(ch == "\t" or " " <= ch <= "~" for ch in value):
        raise error(
            f"{where}: the value of header {name} must be printable ASCII text on one line",
            hint="Quote the value in the configuration file; do not include line breaks.",
        )
    if value != value.strip(" \t"):
        # HTTP does not transmit such white space and httpx2 refuses to send the header.
        raise error(
            f"{where}: the value of header {name} must not begin or end with a space or tab",
            hint="Remove the white space around the value.",
        )
    return value


def _sendable(where: str, what: str, text: str) -> str:
    """``text`` if it can be sent as UTF-8; unpaired surrogates cannot."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise DriverError(
            f"{where}: {what} contains characters that cannot be sent (unpaired surrogates)",
            hint="Decode the text properly before passing it on.",
        ) from None
    return text


def _origin(parts: SplitResult) -> tuple[str, str, int]:
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or _DEFAULT_PORTS.get(scheme, 0)


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _label(method: str, path: str) -> str:
    """``METHOD /path``, the way messages name a request; a path of absurd length is cut."""
    return f"{method} {path if len(path) <= _PATH_CHARS else path[:_PATH_CHARS] + '...'}"


class _Redactor:
    """Removes known secrets from text that may end up in an error message or a log.

    ``declared`` are values that the configuration names as secret (the token): they are removed
    whatever their length.  ``likely`` are values that only look secret (headers with telling
    names); of those, very short ones are left alone, because a ``1`` or an ``on`` would be found
    all over ordinary text.
    """

    def __init__(self, likely: Iterable[str] = (), declared: Iterable[str] = ()) -> None:
        forms: set[str] = set()
        for shortest, secrets in ((4, likely), (1, declared)):
            for secret in secrets:
                # Whoever echoes a value may spell it differently: a library that rejects it quotes it
                # as text or as bytes, an instrument's JSON error body escapes backslashes and quotes.
                spellings = (
                    secret,
                    repr(secret)[1:-1],
                    repr(secret.encode("utf-8", "replace"))[2:-1],
                    jsonlib.dumps(secret)[1:-1],
                )
                forms.update(spelling for spelling in spellings if len(spelling) >= shortest)
        # Longest first, so that "Bearer abc" is replaced before "abc".
        self._secrets = sorted(forms, key=len, reverse=True)
        #: Length of the longest spelling; what a cut through a secret leaves behind is shorter.
        self.longest = len(self._secrets[0]) if self._secrets else 0

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


_NO_SECRETS = _Redactor()


def _reason(exc: BaseException, redact: _Redactor) -> str:
    """What ``exc`` says: one printable line without secrets, of a length fit for a message.

    HTTP libraries quote what they choke on, and that can be everything the peer sent.
    """
    text = _printable(redact(str(exc)))
    return text if len(text) <= 300 else text[:297] + "..."


def _excerpt(content: bytes, redact: _Redactor) -> str:
    """The beginning of ``content`` as one printable line without secrets, for a message."""
    # Secrets are removed first: once white space is collapsed or the text is cut, a secret - or
    # the part of one that the cut left - would no longer be recognised.
    reach = _EXCERPT_CHARS * 4 + redact.longest
    text = redact(content[:reach].decode("utf-8", errors="replace"))
    if len(content) > reach and redact.longest:
        text = text[: -redact.longest]  # the text may end in the first part of a secret
    text = _printable(" ".join(text.split()))
    if len(text) > _EXCERPT_CHARS or len(content) > _EXCERPT_CHARS * 4:
        text = text[:_EXCERPT_CHARS] + "..."
    return text


# -- requests and responses ---------------------------------------------------


class HttpHeaders(Mapping[str, str]):
    """Read-only, case-insensitive HTTP headers.

    Repeated headers are joined with ``", "`` on lookup; :meth:`items_all`
    returns them one by one, in order.
    """

    def __init__(self, items: Mapping[str, str] | Iterable[tuple[str, str]] | None = None) -> None:
        pairs = list(items.items()) if isinstance(items, Mapping) else list(items or ())
        self._items: list[tuple[str, str]] = [(str(k), str(v)) for k, v in pairs]

    def __getitem__(self, name: str) -> str:
        wanted = name.lower()
        values = [v for k, v in self._items if k.lower() == wanted]
        if not values:
            raise KeyError(name)
        return ", ".join(values)

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for k, _ in self._items:
            if k.lower() not in seen:
                seen.add(k.lower())
                yield k

    def __len__(self) -> int:
        return len({k.lower() for k, _ in self._items})

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and any(k.lower() == name.lower() for k, _ in self._items)

    def items_all(self) -> list[tuple[str, str]]:
        """Every header line, repeated names included, in order."""
        return list(self._items)

    def __repr__(self) -> str:
        # Header values can be secrets (cookies, keys): show the names only.
        return f"HttpHeaders({sorted(self)!r})"


class HttpRequest:
    """One request as a driver made it, after validation.

    :attr:`path` is relative to the transport's ``base_url`` and always starts
    with ``/``.  :attr:`content` is the body as sent (the encoded JSON when
    :attr:`json` is set).  :attr:`headers` holds the transport's configured
    headers merged with the request's own, without the token.
    """

    __slots__ = ("content", "headers", "json", "method", "params", "path")

    def __init__(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | list[str]] | None = None,
        headers: HttpHeaders | Mapping[str, str] | None = None,
        json: Any = None,
        content: bytes = b"",
    ) -> None:
        self.method = method
        self.path = path
        self.params: dict[str, str | list[str]] = dict(params or {})
        self.headers = headers if isinstance(headers, HttpHeaders) else HttpHeaders(headers)
        self.json = json
        self.content = content

    def __repr__(self) -> str:
        return f"HttpRequest({_label(self.method, self.path)})"


class HttpResponse:
    """A complete HTTP response.

    :param status: the status code.
    :param headers: response headers (any mapping or list of pairs).
    :param content: the body.

    Emulators build responses with :meth:`of_json` or directly.
    """

    def __init__(
        self,
        status: int,
        *,
        headers: HttpHeaders | Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        content: bytes = b"",
    ) -> None:
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise DriverError(
                f"HttpResponse: {_shown(status)} is not an HTTP status code",
                hint="Use a number from 100 to 599, for example 200.",
            )
        if not isinstance(content, bytes | bytearray):
            raise DriverError(
                f"HttpResponse: content must be bytes, not {type(content).__name__}",
                hint="Use HttpResponse.of_json(body) for a JSON body.",
            )
        self.status = status
        self.headers = headers if isinstance(headers, HttpHeaders) else HttpHeaders(headers)
        self.content = bytes(content)
        #: The request this answers; set by the transport.
        self.request: HttpRequest | None = None
        self._redact = _NO_SECRETS

    @classmethod
    def of_json(
        cls, body: Any, status: int = 200, *, headers: Mapping[str, str] | None = None
    ) -> HttpResponse:
        """A response whose body is ``body`` encoded as JSON."""
        merged = {"Content-Type": "application/json", **dict(headers or {})}
        return cls(status, headers=merged, content=_encode_json(body, "HttpResponse.of_json"))

    @property
    def ok(self) -> bool:
        """``True`` for a 2xx status."""
        return 200 <= self.status < 300

    @property
    def reason(self) -> str:
        try:
            return http.HTTPStatus(self.status).phrase
        except ValueError:
            return ""

    @property
    def text(self) -> str:
        """The body as text, in the charset the server declared (UTF-8 if none)."""
        charset = "utf-8"
        for part in self.headers.get("content-type", "").split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                charset = value.strip("\"' ")
        try:
            return self.content.decode(charset, errors="replace")
        except (LookupError, ValueError):
            # An unknown name, or one of Python's codecs that is not a text encoding at all.
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """The body parsed as JSON; :class:`~labmux.errors.CommunicationError` if it is not JSON."""
        where = "response" if self.request is None else _label(self.request.method, self.request.path)
        if not self.content.strip():
            raise CommunicationError(
                f"{where}: expected a JSON body, got an empty one (HTTP {self.status})",
                hint="The instrument answered without data; check the path and the API version.",
            )
        try:
            return jsonlib.loads(self.content)
        except RecursionError:
            raise CommunicationError(
                f"{where}: the JSON body is nested too deeply to read (HTTP {self.status})",
                hint="The instrument sent a malformed document; check the path and the API version.",
            ) from None
        except (ValueError, UnicodeDecodeError) as exc:
            raise CommunicationError(
                f"{where}: the body is not JSON (HTTP {self.status}): {_excerpt(self.content, self._redact)}",
                hint="The path may lead to a web page or a proxy rather than the instrument's API; check "
                "base_url and the path.",
            ) from exc

    def __repr__(self) -> str:
        return f"HttpResponse({self.status}, {len(self.content)} bytes)"


#: What an emulator handler may return: a response, ``(status, json_body)`` or a JSON body (status 200).
HttpHandler = Callable[[HttpRequest], "HttpResponse | tuple[int, Any] | Any | Awaitable[Any]"]

Expect = Literal["any"] | int | Iterable[int] | None


def _encode_json(body: Any, where: str) -> bytes:
    try:
        return jsonlib.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except RecursionError:
        raise DriverError(
            f"{where}: the JSON body cannot be encoded: it is nested too deeply",
            hint="Flatten the data structure.",
        ) from None
    except (TypeError, ValueError) as exc:
        raise DriverError(
            f"{where}: the JSON body cannot be encoded: {_reason(exc, _NO_SECRETS)}",
            hint="Use only dicts, lists, strings, finite numbers, booleans and None.",
        ) from exc


def _decode_own_json(body: bytes, where: str) -> Any:
    """Parse JSON that :func:`_encode_json` produced (the emulator gets a private copy of the body)."""
    try:
        return jsonlib.loads(body)
    except (RecursionError, ValueError):
        raise DriverError(
            f"{where}: the JSON body cannot be encoded: it is nested too deeply or holds numbers too "
            "large to read back",
            hint="Flatten the data structure and keep numbers within the usual ranges.",
        ) from None


def _expected(expect: object) -> frozenset[int] | Literal["any", "2xx"]:
    if expect is None:
        return "2xx"
    if expect == "any":
        return "any"
    codes = [expect] if isinstance(expect, int) else expect
    if isinstance(codes, Iterable) and not isinstance(codes, str | bytes):
        out: frozenset[object] = frozenset()
        with contextlib.suppress(TypeError):  # unhashable members, such as a list of lists
            out = frozenset(codes)
        if out and all(isinstance(c, int) and not isinstance(c, bool) and 100 <= c <= 599 for c in out):
            return frozenset(c for c in out if isinstance(c, int))
    raise DriverError(
        f"request: expect={_shown(expect)} is not valid",
        hint="Use None (any 2xx), 'any', a status code or a set of status codes such as {200, 409}.",
    )


def _status_hint(status: int, response: HttpResponse) -> str:
    if 300 <= status < 400:
        location = response._redact(response.headers.get("location", "(no Location header)"))
        return (
            f"The instrument redirected the request to {_printable(location)[:200]}. Correct base_url, or set "
            "follow_redirects: true in the transport settings."
        )
    if status in (401, 403):
        return (
            "The instrument refused the credentials or the account lacks the rights: check the transport's "
            "token and headers settings (not shown here)."
        )
    if status in (404, 405, 410):
        return "This path or method does not exist on the instrument: check base_url and the API version."
    if status in (400, 422):
        return "The instrument rejected the request's parameters; check them against its API documentation."
    if status in (409, 423, 425):
        return "The instrument's state does not allow this now (busy, locked, a run in progress); query its state."
    if status in (408, 429, 503):
        return "The instrument is busy or limiting requests; wait a moment and retry."
    if status >= 500:
        return (
            "The instrument reported an internal error; check its display or log, then retry or reconnect it."
        )
    return "The instrument answered with a status the driver did not expect."


class _ExchangeLock:
    """An asyncio lock that the owning task may re-enter.

    An asyncio lock belongs to the event loop in which tasks first had to wait
    for it.  A transport object can outlive a loop (a script that calls
    ``asyncio.run`` once per step), so each loop gets a lock of its own;
    whatever held the previous one ended with its loop.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._owner: asyncio.Task[Any] | None = None

    @contextlib.asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        task = asyncio.current_task()
        if task is not None and self._owner is task:
            yield
            return
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._lock, self._loop, self._owner = asyncio.Lock(), loop, None
        async with self._lock:
            self._owner = task
            try:
                yield
            finally:
                self._owner = None


# -- the shared request logic ---------------------------------------------------


class BaseHttpTransport(BaseTransport):
    """What every HTTP transport offers a driver: :meth:`request` and its shorthands.

    Drivers declare ``transport_kind = "http"`` and type their transport as
    this class, so that they run unchanged against :class:`HttpTransport` and
    :class:`EmulatedHttpTransport`.
    """

    kind = "http"

    def __init__(self, *, timeout_s: float = 10.0, where: str = "http transport") -> None:
        super().__init__()
        self.timeout_s = _positive(where, "timeout_s", timeout_s)
        self._exchange_lock = _ExchangeLock()
        self._failure: CommunicationError | None = None
        self._redact = _NO_SECRETS
        self._default_headers: list[tuple[str, str]] = []

    # -- for subclasses ---------------------------------------------------

    @abstractmethod
    async def _exchange(self, request: HttpRequest, timeout_s: float) -> HttpResponse:
        """Carry out one validated request and return the complete response.

        Called with the exchange lock held, inside the request's time limit.
        Raise :class:`~labmux.errors.LabmuxError` subclasses only; call
        :meth:`_lost` for failures after which the connection cannot be trusted.
        """

    def _lost(self, error: CommunicationError) -> CommunicationError:
        """Remember ``error``: every later request fails with it until the transport reopens."""
        self._failure = error
        return error

    def _resolve(self, path: str) -> str:
        """Validate ``path`` and return it relative to the base URL, starting with ``/``."""
        return _relative_path(path, None, "")

    # -- public API -------------------------------------------------------

    def exclusive(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Hold the transport for several requests that must not be interleaved with others.

        Re-entrant for the task that holds it::

            async with self.transport.exclusive():
                await self.transport.post("/run", json={"protocol": name})
                state = (await self.transport.get("/run")).json()
        """
        return self._exchange_lock.hold()

    async def request(
        self,
        method: str,
        path: str = "",
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """Send one request and return the complete response.

        :param method: ``GET``, ``POST``, ... (any case).
        :param path: joined to ``base_url`` with exactly one ``/`` between them, so ``"status"``
            and ``"/status"`` mean the same; ``""`` and ``"/"`` name ``base_url`` itself, with a
            trailing slash.  An absolute URL is accepted only if it lies under ``base_url``.  Put
            query parameters in ``params``, not in the path.
        :param json: body sent as JSON (``None`` sends no body).
        :param params: query parameters; values may be text, numbers, booleans or lists of them.
        :param headers: extra headers for this request.
        :param content: raw body (text is sent as UTF-8); not together with ``json``.
        :param timeout_s: time limit for the whole exchange (default: the transport's ``timeout_s``).
        :param expect: ``None`` accepts any 2xx status, a status or set of statuses accepts exactly
            those, ``"any"`` accepts everything.  Any other status raises
            :class:`~labmux.errors.DeviceError` with ``device_code`` set to the status.
        """
        prepared = self._prepare(method, path, json, params, headers, content)
        accepted = _expected(expect)
        limit = (
            self.timeout_s if timeout_s is None else _positive("request", "timeout_s", timeout_s, DriverError)
        )
        where = _label(prepared.method, prepared.path)
        async with self._exchange_lock.hold():
            if not self.is_open:
                raise CommunicationError(f"{where}: transport is not open", hint="Connect the device first.")
            if self._failure is not None:
                raise CommunicationError(
                    f"{where}: the connection was lost earlier ({self._failure.message})",
                    hint=self._failure.hint or _LOST_HINT,
                )
            try:
                async with asyncio.timeout(limit):
                    response = await self._exchange(prepared, limit)
            except TimeoutError:
                raise CommandTimeoutError(
                    f"{where}: no complete response within {limit:g} s", hint=_TIMEOUT_HINT
                ) from None
        response.request = prepared
        response._redact = self._redact
        if accepted == "any" or (response.ok if accepted == "2xx" else response.status in accepted):
            return response
        excerpt = _excerpt(response.content, self._redact)
        raise DeviceError(
            f"{where}: HTTP {response.status} {response.reason}".rstrip()
            + (f": {excerpt}" if excerpt else ""),
            device_code=response.status,
            hint=_status_hint(response.status, response),
        )

    async def get(
        self,
        path: str = "",
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """``GET`` request; see :meth:`request`."""
        return await self.request(
            "GET", path, params=params, headers=headers, timeout_s=timeout_s, expect=expect
        )

    async def post(
        self,
        path: str = "",
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """``POST`` request; see :meth:`request`."""
        return await self.request(
            "POST",
            path,
            json=json,
            params=params,
            headers=headers,
            content=content,
            timeout_s=timeout_s,
            expect=expect,
        )

    async def put(
        self,
        path: str = "",
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """``PUT`` request; see :meth:`request`."""
        return await self.request(
            "PUT",
            path,
            json=json,
            params=params,
            headers=headers,
            content=content,
            timeout_s=timeout_s,
            expect=expect,
        )

    async def patch(
        self,
        path: str = "",
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """``PATCH`` request; see :meth:`request`."""
        return await self.request(
            "PATCH",
            path,
            json=json,
            params=params,
            headers=headers,
            content=content,
            timeout_s=timeout_s,
            expect=expect,
        )

    async def delete(
        self,
        path: str = "",
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
        expect: Expect = None,
    ) -> HttpResponse:
        """``DELETE`` request; see :meth:`request`."""
        return await self.request(
            "DELETE", path, json=json, params=params, headers=headers, timeout_s=timeout_s, expect=expect
        )

    # -- validation -------------------------------------------------------

    def _prepare(
        self,
        method: object,
        path: object,
        json: Any,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str] | None,
        content: bytes | str | None,
    ) -> HttpRequest:
        if not isinstance(method, str) or not _TOKEN_CHARS.match(method):
            raise DriverError(
                f"request: {_shown(method)} is not an HTTP method", hint="For example GET or POST."
            )
        verb = method.upper()
        if not isinstance(path, str):
            raise DriverError(
                f"{verb}: path must be text, not {type(path).__name__}", hint="For example '/status'."
            )
        relative = self._resolve(path)
        where = _label(verb, relative)
        merged = list(self._default_headers)
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise DriverError(f"{where}: headers must be a mapping", hint="For example {'X-Id': '1'}.")
            for name, value in headers.items():
                key = _header_name(where, name, DriverError)
                merged = [(k, v) for k, v in merged if k.lower() != key.lower()]
                merged.append((key, _header_value(where, key, value, DriverError)))
        body = b""
        if json is not None and content is not None:
            raise DriverError(
                f"{where}: pass either json or content, not both",
                hint="json= sends a JSON document; content= sends raw bytes or text.",
            )
        if json is not None:
            body = _encode_json(json, where)
            # The emulator gets a private copy, as a server would.
            json = _decode_own_json(body, where)
            if not any(k.lower() == "content-type" for k, _ in merged):
                merged.append(("Content-Type", "application/json"))
        elif isinstance(content, str):
            body = _sendable(where, "content", content).encode("utf-8")
        elif isinstance(content, bytes | bytearray):
            body = bytes(content)
        elif content is not None:
            raise DriverError(
                f"{where}: content must be bytes or text, not {type(content).__name__}",
                hint="Use json= for structured data.",
            )
        return HttpRequest(
            verb,
            relative,
            params=_query(where, params),
            headers=HttpHeaders(merged),
            json=json,
            content=body,
        )


def _query(where: str, params: Mapping[str, Any] | None) -> dict[str, str | list[str]]:
    """Query parameters as text, converted the way httpx2 converts them."""

    def text(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str | int | float):
            try:
                written = str(value)
            except ValueError:  # Python does not print whole numbers of more than a few thousand digits
                raise DriverError(
                    f"{where}: a query parameter is a number too large to send",
                    hint="Query parameters are short values; large data belongs in the body.",
                ) from None
            return _sendable(where, "a query parameter", written)
        raise DriverError(
            f"{where}: query parameter values must be text, numbers or booleans, not {type(value).__name__}",
            hint="Convert the value to text first.",
        )

    if params is None:
        return {}
    if not isinstance(params, Mapping):
        raise DriverError(f"{where}: params must be a mapping", hint="For example params={'channel': 1}.")
    out: dict[str, str | list[str]] = {}
    for key, value in params.items():
        if not isinstance(key, str):
            raise DriverError(f"{where}: query parameter names must be text", hint="For example 'channel'.")
        _sendable(where, "a query parameter name", key)
        out[key] = [text(v) for v in value] if isinstance(value, list | tuple) else text(value)
    return out


def _relative_path(path: str, base: SplitResult | None, base_path: str) -> str:
    """``path`` relative to the base URL, starting with ``/``.  Refuses anything that leaves it."""
    where = f"path {_printable(path)[:100]!r}"
    if any(ch.isspace() or not ch.isprintable() for ch in path):
        raise DriverError(
            f"{where}: paths must not contain spaces or control characters", hint="Percent-encode them."
        )
    try:
        parts = urlsplit(path)
        origin = _origin(parts)  # reads the port, which may not be a number
    except ValueError:
        raise DriverError(
            f"{where}: this is not a valid URL or path",
            hint="Pass a path relative to base_url, for example '/status'.",
        ) from None
    if parts.query or parts.fragment or "?" in path or "#" in path:
        raise DriverError(
            f"{where}: put query parameters in params=, not in the path",
            hint="For example get('/wells', params={'plate': 1}).",
        )
    target = parts.path
    if parts.scheme or parts.netloc or path.startswith("//"):
        if (
            base is None
            or parts.username is not None
            or parts.password is not None
            or origin != _origin(base)
        ):
            hint = (
                "Pass paths relative to base_url. Absolute URLs are accepted only for base_url's own "
                "origin, so that the token can never be sent elsewhere."
            )
            if not parts.netloc and not path.startswith("//"):
                hint += (
                    f" If {_printable(path)[:60]!r} is meant as a path, start it with '/': text before "
                    "a ':' reads as a URL scheme."
                )
            raise ConfigurationError(
                f"{where}: refusing to send a request to another server than base_url", hint=hint
            )
        prefix = base_path.rstrip("/")
        if target != prefix and not target.startswith(prefix + "/"):
            raise ConfigurationError(
                f"{where}: the URL is outside base_url",
                hint=f"Use paths below base_url's path {prefix or '/'}.",
            )
        target = target[len(prefix) :]
    segments = target.split("/")
    if any(segment in (".", "..") for segment in segments):
        raise DriverError(f"{where}: '.' and '..' segments are not allowed", hint="Give the path explicitly.")
    return "/" + target.lstrip("/")


# -- the real transport -----------------------------------------------------------


class _RefusedRedirectError(Exception):
    """Raised by the request hook to stop httpx2 sending to another origin."""


class _ClosedMeanwhileError(Exception):
    """Raised inside httpx2 to stop a request whose transport was closed before it could be sent."""


#: The steps of httpx2 before which a request of a closed transport is stopped: no socket exists at
#: the first, and at the second httpx2 closes the connection it has just made.  (Raising at other
#: steps would leave a socket open.)
_STOP_BEFORE = frozenset({"connection.connect_tcp.started", "http11.send_request_headers.started"})


class HttpTransport(BaseHttpTransport):
    """Talk to an instrument's HTTP / REST API.

    Configuration::

        transport:
          type: http
          base_url: "http://192.168.1.40:31950"
          timeout_s: 10
          headers: {Opentrons-Version: "3"}
          token: "..."            # sent as "Authorization: Bearer ..."

    :param base_url: ``http://`` or ``https://`` URL of the API, optionally with a path prefix
        (``https://reader.lab.local/api/v2``).  Every request path is joined to it.  Credentials in
        the URL (``https://user:pw@host``) are refused: use ``token`` or ``headers``.  Required.
    :param timeout_s: default time limit for a whole exchange - connecting, sending, the response
        headers and the complete body (default 10).  A request can pass its own.
    :param connect_timeout_s: time limit for opening a connection (default 5), within ``timeout_s``.
    :param headers: headers sent with every request, for example an API version header.  Header
        values are never shown by ``describe()``, only their names.  ``Accept: application/json``
        is sent unless an ``Accept`` header is configured here.
    :param token: secret sent with every request in ``token_header``.  Never shown, logged or put
        into an error message.  It is sent only to ``base_url``'s origin.  Over plain ``http://``
        anyone on the network can read it.
    :param token_header: header that carries the token (default ``Authorization``).
    :param token_prefix: text before the token in that header (default ``Bearer``; ``""`` or
        ``null`` for none, as for ``token_header: X-Api-Key``).
    :param verify_tls: for ``https://``: ``true`` (default) checks the certificate against the
        usual public certificate authorities, a path names a CA certificate file (or directory) to
        trust instead - the usual choice for an instrument's self-signed certificate - and
        ``false`` switches checking off (isolated networks only).
    :param follow_redirects: follow 3xx redirects (default ``false``).  Redirects to another origin
        are refused either way; an unfollowed redirect is an unexpected status.
    :param keep_alive: reuse connections between requests (default ``true``).  Set ``false`` for
        instrument servers that mishandle persistent connections - that answer twice, announce a
        wrong body length or send replies nobody asked for: every request then opens its own
        connection and asks the server to close it, and whatever follows the response is ignored.
    :param max_response_bytes: largest body accepted (default 32 MiB); a larger one is a
        communication error, not an out-of-memory condition.

    What to expect:

    * **Opening** checks that something accepts TCP connections at ``base_url``'s host and port,
      so that a wrong address fails when the device connects, not at its first command.  It sends
      no HTTP request.
    * **Time limits and cancellation.**  A request that times out or is cancelled abandons its
      connection; a reply that arrives later is discarded with it and cannot become the answer to
      the next request.  The instrument may still have acted on the request.
    * **Data beyond the response.**  With ``keep_alive``, a response that is followed by more
      data on its connection - a second response, a body longer than announced - is not trusted,
      because it is not certain which data answers what: the request fails with a
      :class:`~labmux.errors.CommunicationError`, the connection is given up, and the next request
      starts on a new one, so the surplus can never be taken for its answer.  Blank lines after a
      response, which some servers add, cost only the connection.  A reply that arrives unasked
      between two requests is seen before the next one is sent, and that request goes out on a
      new connection.  Seeing it needs the event loop to leave unread data in the socket, which
      the loop Python uses on Windows (the proactor loop) does not: there a connection is never
      reused, each request opens its own.  What no HTTP client can catch is a reply that arrives
      unasked while the *next* request is already under way; use ``keep_alive: false`` with an
      instrument that does this.
    * **Lost connections.**  A connection that cannot be made, or that fails during an exchange,
      marks the transport as lost: that request and every later one fail with
      :class:`~labmux.errors.CommunicationError` until the device is reconnected.  Time-outs do not.
    * **One exchange at a time** per transport; concurrent requests wait their turn.
    * **Cookies** that the instrument sets are kept and sent back with the requests that follow,
      until the transport is closed.  :class:`EmulatedHttpTransport` keeps none: a driver that
      has to work with both passes its session in ``headers``.
    * **One event loop.**  The transport belongs to the event loop it was opened in.  Used from
      another one - typically after a program let its loop end without closing the transport -
      every request fails with an error that says so, until it is closed and opened again.
    * Environment variables (``HTTP_PROXY``, ``SSL_CERT_FILE``, ``.netrc``) are ignored: requests
      always go straight to ``base_url``.

    Not run against real instruments yet.
    """

    def __init__(
        self,
        *,
        base_url: str,
        timeout_s: float = 10.0,
        connect_timeout_s: float = 5.0,
        headers: Mapping[str, str] | None = None,
        token: str | None = None,
        token_header: str = "Authorization",
        token_prefix: str | None = "Bearer",
        verify_tls: bool | str = True,
        follow_redirects: bool = False,
        keep_alive: bool = True,
        max_response_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        where = "http transport"
        super().__init__(timeout_s=timeout_s, where=where)
        self._base, self.base_url = _base_url(base_url)
        self.connect_timeout_s = _positive(where, "connect_timeout_s", connect_timeout_s)
        configured: list[tuple[str, str]] = []
        if headers is not None:
            if not isinstance(headers, Mapping):
                raise ConfigurationError(
                    f"{where}: headers must be a mapping of header names to values",
                    hint="For example headers: {Opentrons-Version: '3'}",
                )
            for name, value in headers.items():
                key = _header_name(where, name, ConfigurationError)
                configured.append((key, _header_value(where, key, value, ConfigurationError)))
        self.token_header = _header_name(where, token_header, ConfigurationError)
        if token_prefix is not None and (
            not isinstance(token_prefix, str) or not all(" " < ch <= "~" for ch in token_prefix)
        ):
            raise ConfigurationError(
                f"{where}: token_prefix must be one word such as Bearer, or empty",
                hint="Use token_prefix: '' when the header carries the bare token.",
            )
        self.token_prefix = token_prefix or ""
        likely_secrets = [v for k, v in configured if _SECRET_HEADER.search(k)]
        declared_secrets: list[str] = []
        self._token_value: str | None = None
        if token is not None:
            if not isinstance(token, str) or not token:
                raise ConfigurationError(
                    f"{where}: token must be non-empty text", hint="Leave token out if the API needs none."
                )
            if token != token.strip():
                # Refused here, without echoing it: httpx2 would refuse the header at the first
                # request and quote the value.
                raise ConfigurationError(
                    f"{where}: token must not begin or end with white space",
                    hint="Remove it; a line break at the end of a secrets file or of an environment "
                    "variable is the usual cause.",
                )
            if any(k.lower() == self.token_header.lower() for k, _ in configured):
                # The header would win and the token would silently not be sent.
                raise ConfigurationError(
                    f"{where}: token and headers both set the {self.token_header} header",
                    hint="Give the credential once: as token (with token_header and token_prefix), or as "
                    "an entry of headers.",
                )
            value = f"{self.token_prefix} {token}" if self.token_prefix else token
            _header_value(where, self.token_header, value, ConfigurationError)
            self._token_value = value
            declared_secrets = [token, value]
        self._redact = _Redactor(likely_secrets, declared_secrets)
        checking = _boolean_word(verify_tls) if not isinstance(verify_tls, int) else None
        if isinstance(verify_tls, bool):
            checking = verify_tls
        if checking is None:
            if not isinstance(verify_tls, str) or not verify_tls.strip():
                raise ConfigurationError(
                    f"{where}: verify_tls must be true, false or the path of a CA certificate file, "
                    f"not {_shown(verify_tls)}",
                    hint="For example verify_tls: /etc/labmux/reader-ca.pem",
                )
            if not os.path.exists(verify_tls):
                raise ConfigurationError(
                    f"{where}: verify_tls file {_shown(verify_tls, 300)} does not exist",
                    hint="Give the path of the instrument's CA certificate (PEM), true for the public "
                    "certificate authorities, or false to switch checking off.",
                )
        self.verify_tls: bool | str = verify_tls if checking is None else checking
        if isinstance(self.verify_tls, str):
            # A file that holds no certificate is refused now, not when the device connects.
            self._tls_context()
        self.follow_redirects = _flag(where, "follow_redirects", follow_redirects)
        self.keep_alive = _flag(where, "keep_alive", keep_alive)
        self.max_response_bytes = _whole(where, "max_response_bytes", max_response_bytes, "33554432")
        self._configured_headers = configured
        self._default_headers = list(configured)
        if not any(name.lower() == "accept" for name, _ in configured):
            # A configured Accept replaces this one; two Accept lines would leave the choice to the server.
            self._default_headers.insert(0, ("Accept", "application/json"))
        if not self.keep_alive:
            self._default_headers.append(("Connection", "close"))
        # Fail when the configuration is loaded, not at the first command.
        httpx2 = _httpx2()
        try:
            # httpx2's reading of the address is the one that counts: it is what requests are sent
            # to and what a redirect is compared with (an international host name becomes xn--...).
            url = httpx2.URL(self.base_url)
            host = url.raw_host.decode("ascii")
            port = url.port or _DEFAULT_PORTS[url.scheme]
        except (httpx2.InvalidURL, ValueError, KeyError) as exc:
            raise ConfigurationError(
                f"{where}: base_url {_printable(self.base_url)[:200]!r} is not a valid URL: "
                f"{_reason(exc, _NO_SECRETS)}",
                hint="For example base_url: http://192.168.1.40:31950",
            ) from None
        self._host, self._port = host, port
        self._destination = (url.scheme, url.raw_host, port)
        self._client: Any = None
        self._pool: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._uninspectable = False
        #: Whether a kept connection can be checked for data that arrived after its response.
        self._idle_visible = True

    def __repr__(self) -> str:
        return f"HttpTransport(base_url={self.base_url!r})"

    def _resolve(self, path: str) -> str:
        return _relative_path(path, self._base, self._base.path)

    @property
    def _origin_text(self) -> str:
        return f"{self._base.scheme}://{self._base.netloc}"

    # -- lifecycle ----------------------------------------------------------

    async def _open(self) -> None:
        httpx2 = _httpx2()
        self._failure = None
        verify = self._tls_context()
        await self._probe()
        default_headers = list(self._default_headers)
        if self._token_value is not None:
            default_headers.append((self.token_header, self._token_value))
        try:
            # The connection pool is built here, not by the client, because _round_trip needs it.
            pool = httpx2.AsyncHTTPTransport(
                verify=verify,
                trust_env=False,
                limits=httpx2.Limits(
                    max_connections=1,
                    max_keepalive_connections=1 if self.keep_alive else 0,
                    keepalive_expiry=_KEEPALIVE_EXPIRY_S,
                ),
            )
            # Redirects are followed in _exchange, one response at a time.
            client = httpx2.AsyncClient(
                transport=pool,
                headers=default_headers,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx2.Timeout(self.timeout_s, connect=self.connect_timeout_s),
                event_hooks={"request": [self._check_destination]},
            )
        except (ValueError, TypeError, OSError) as exc:
            raise ConfigurationError(
                f"http transport: cannot set up the HTTP client: {type(exc).__name__}: "
                f"{_reason(exc, self._redact)}",
                hint="Check the transport settings.",
            ) from exc
        self._client, self._pool, self._loop = client, pool, asyncio.get_running_loop()
        self._idle_visible = _idle_data_visible(self._loop)

    def _tls_context(self) -> ssl.SSLContext | bool:
        if not isinstance(self.verify_tls, str):
            return self.verify_tls
        try:
            if os.path.isdir(self.verify_tls):
                return ssl.create_default_context(capath=self.verify_tls)
            return ssl.create_default_context(cafile=self.verify_tls)
        except (OSError, ssl.SSLError, ValueError) as exc:
            raise ConfigurationError(
                f"http transport: cannot load the CA certificate {_shown(self.verify_tls, 300)}: "
                f"{_reason(exc, _NO_SECRETS)}",
                hint="verify_tls must name a PEM file holding the instrument's CA certificate.",
            ) from exc

    async def _probe(self) -> None:
        """Check that something accepts TCP connections at base_url, without sending a request."""
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(self.connect_timeout_s):
                _, writer = await asyncio.open_connection(self._host, self._port)
        except TimeoutError:
            raise CommunicationError(
                f"cannot reach {self._origin_text}: no answer within {self.connect_timeout_s:g} s",
                hint=_UNREACHABLE_HINT,
            ) from None
        except OSError as exc:
            raise CommunicationError(
                f"cannot connect to {self._origin_text}: {exc.strerror or exc}", hint=_UNREACHABLE_HINT
            ) from exc
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(OSError, TimeoutError):
                    async with asyncio.timeout(_CLOSE_WAIT_S):
                        await writer.wait_closed()

    async def _close(self) -> None:
        client, self._client = self._client, None
        self._pool = self._loop = None
        self._failure = None
        if client is None:
            return
        try:
            async with asyncio.timeout(_CLOSE_WAIT_S):
                await client.aclose()
        except Exception as exc:  # closing must never fail; the connections are gone either way
            _log.debug("http transport: error while closing: %s", type(exc).__name__)

    async def _check_destination(self, request: Any) -> None:
        url = request.url
        if (url.scheme, url.raw_host, url.port or _DEFAULT_PORTS.get(url.scheme, 0)) != self._destination:
            raise _RefusedRedirectError(f"{url.scheme}://{url.netloc.decode('ascii', 'replace')}")

    # -- one exchange -----------------------------------------------------

    async def _exchange(self, request: HttpRequest, timeout_s: float) -> HttpResponse:
        httpx2 = _httpx2()
        client, pool = self._client, self._pool
        where = _label(request.method, request.path)
        if client is None or pool is None:
            raise CommunicationError(f"{where}: transport is not open", hint="Connect the device first.")
        if asyncio.get_running_loop() is not self._loop:
            # Its connections belong to that loop; using them here fails in ways nobody can read.
            raise CommunicationError(
                f"{where}: the transport was opened in another event loop, which cannot be reached "
                "from this one",
                hint=_LOOP_HINT,
            )
        url = self.base_url.rstrip("/") + request.path

        async def watch(step: str, info: Mapping[str, Any]) -> None:
            # httpx2 reports every step it takes.  close() ends a request that waits for its response,
            # but it cannot reach one that is still connecting: such a request stops itself here,
            # before it sends a command to an instrument that has been disconnected meanwhile.
            if step in _STOP_BEFORE and self._client is not client:
                raise _ClosedMeanwhileError

        try:
            built = client.build_request(
                request.method,
                url,
                params=request.params or None,
                headers=request.headers.items_all(),
                content=request.content or None,
                timeout=httpx2.Timeout(timeout_s, connect=min(self.connect_timeout_s, timeout_s)),
                extensions={"trace": watch},
            )
        except Exception as exc:  # httpx2 refused the URL or a header; nothing was sent
            raise DriverError(
                f"{where}: the request cannot be sent: {type(exc).__name__}: {_reason(exc, self._redact)}",
                hint="Check the path, query parameters and headers the driver passes; large data belongs "
                "in the body, not in the URL.",
            ) from None
        try:
            for _ in range(_MAX_REDIRECTS + 1):
                response, onward = await self._round_trip(client, pool, built, where)
                if onward is None:
                    return response
                built = onward
            raise CommunicationError(
                f"{where}: too many redirects", hint="Correct base_url so that it points at the API directly."
            )
        except LabmuxError:
            raise
        except _ClosedMeanwhileError:
            raise CommunicationError(
                f"{where}: the transport was closed during the request", hint=_CLOSED_HINT
            ) from None
        except _RefusedRedirectError as exc:
            raise CommunicationError(
                f"{where}: refused to follow a redirect to another server ({_reason(exc, self._redact)})",
                hint="The token is only ever sent to base_url's origin. If the instrument's API really "
                "lives there, change base_url.",
            ) from None
        except httpx2.TimeoutException as exc:
            if isinstance(exc, httpx2.ConnectTimeout):
                raise CommandTimeoutError(
                    f"{where}: could not connect to {self._origin_text} within "
                    f"{min(self.connect_timeout_s, timeout_s):g} s",
                    hint=_UNREACHABLE_HINT,
                ) from None
            raise CommandTimeoutError(
                f"{where}: no complete response within {timeout_s:g} s", hint=_TIMEOUT_HINT
            ) from None
        except httpx2.LocalProtocolError as exc:
            raise DriverError(
                f"{where}: the request is not valid HTTP: {_reason(exc, self._redact)}",
                hint="Check the method, headers and body the driver passes.",
            ) from None
        except httpx2.DecodingError as exc:
            raise CommunicationError(
                f"{where}: the response body could not be decoded: {_reason(exc, self._redact)}",
                hint="The instrument sent a malformed compressed body; retry, and report it if it persists.",
            ) from None
        except (httpx2.TransportError, OSError) as exc:
            raise self._failed(where, client, exc) from None
        except httpx2.HTTPError as exc:
            raise CommunicationError(
                f"{where}: {type(exc).__name__}: {_reason(exc, self._redact)}", hint=_LOST_HINT
            ) from None
        except Exception as exc:  # whatever else the HTTP client raises must not reach a driver raw
            raise self._failed(where, client, exc) from exc

    async def _round_trip(self, client: Any, pool: Any, built: Any, where: str) -> tuple[HttpResponse, Any]:
        """Send ``built`` and read the complete response.

        Returns the response and, when it is a redirect that is to be followed, the request to send
        next (otherwise ``None``).  A connection that is kept for the next request is first checked
        for data beyond this response.
        """
        if _surplus(pool) != b"":
            # Cannot happen while the check below works; if an exchange ever ends without it, what it
            # left behind is still never read as the answer to this request.
            await pool.aclose()
        response = await client.send(built, stream=True, follow_redirects=False)
        try:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > self.max_response_bytes:
                    raise CommunicationError(
                        f"{where}: the response is larger than max_response_bytes "
                        f"({self.max_response_bytes} bytes)",
                        hint="Request less data at a time, or raise max_response_bytes in the transport "
                        "settings if the instrument really sends this much.",
                    )
        finally:
            await response.aclose()
        # Nothing between the last read above and this check lets other code run, so a timeout or a
        # cancellation cannot come between a response and the check of its connection.
        surplus = _surplus(pool)
        if surplus is None or surplus or not self._idle_visible:
            # httpx2 would read these bytes as the start of the next response: never reuse this connection.
            # Nor one on which bytes that arrive from now on could not be seen before the next request.
            await pool.aclose()
        if surplus is None:
            if not self._uninspectable:
                self._uninspectable = True
                _log.warning(
                    "http transport %s: this version of httpx2 does not show whether a kept connection "
                    "holds unread data, so connections are not reused",
                    self._origin_text,
                )
        elif surplus.strip():
            raise CommunicationError(
                f"{where}: the instrument sent more data after its response ({len(surplus)} bytes, "
                f"starting {_excerpt(surplus, self._redact)[:60]!r})",
                hint=_SURPLUS_HINT,
            )
        status = response.status_code
        if not 100 <= status <= 599:
            raise CommunicationError(
                f"{where}: the instrument answered with status {status}, which HTTP does not have",
                hint="Whatever answers at base_url does not speak proper HTTP; check base_url and its port.",
            )
        answer = HttpResponse(status, headers=response.headers.multi_items(), content=bytes(body))
        if not (self.follow_redirects and response.has_redirect_location):
            return answer, None
        if response.next_request is None:
            raise CommunicationError(
                f"{where}: HTTP {status} redirects to a location that is not a valid URL",
                hint="Correct base_url so that it points at the API directly.",
            )
        return answer, response.next_request

    def _failed(self, where: str, client: Any, exc: BaseException) -> CommunicationError:
        """The error for a connection that failed; it marks the transport as lost.

        Unless the transport was closed meanwhile: then that is the cause, and the failure must not
        outlive the close - the transport may be open again already, with a new connection.
        """
        if self._client is not client:
            return CommunicationError(
                f"{where}: the transport was closed during the request", hint=_CLOSED_HINT
            )
        return self._lost(self._translate(where, exc))

    def _translate(self, where: str, exc: BaseException) -> CommunicationError:
        """A transport-level failure of httpx2 as a CommunicationError with a hint."""
        httpx2 = _httpx2()
        detail = _reason(exc, self._redact) or type(exc).__name__
        if not isinstance(exc, httpx2.HTTPError | OSError) and detail != type(exc).__name__:
            detail = f"{type(exc).__name__}: {detail}"
        chain: list[BaseException] = []
        cause: BaseException | None = exc
        while cause is not None and len(chain) < 10:
            chain.append(cause)
            cause = cause.__cause__ or cause.__context__
        if any(isinstance(e, ssl.SSLError) for e in chain) or "CERTIFICATE" in detail.upper():
            return CommunicationError(
                f"{where}: TLS failure with {self._origin_text}: {detail}", hint=_TLS_HINT
            )
        if isinstance(exc, httpx2.ConnectError):
            return CommunicationError(
                f"{where}: cannot connect to {self._origin_text}: {detail}", hint=_UNREACHABLE_HINT
            )
        return CommunicationError(
            f"{where}: the connection to {self._origin_text} failed during the exchange: {detail}",
            hint=_LOST_HINT,
        )

    def describe(self) -> dict[str, Any]:
        return {
            "type": "http",
            "base_url": self.base_url,
            "timeout_s": self.timeout_s,
            "connect_timeout_s": self.connect_timeout_s,
            "headers": sorted(name for name, _ in self._configured_headers),
            "authenticated": self._token_value is not None,
            "token_header": self.token_header if self._token_value is not None else None,
            "verify_tls": self.verify_tls,
            "follow_redirects": self.follow_redirects,
            "keep_alive": self.keep_alive,
            "max_response_bytes": self.max_response_bytes,
        }


def _idle_data_visible(loop: asyncio.AbstractEventLoop) -> bool:
    """Whether httpx2 can see data that arrives on a kept connection between two requests.

    Before it reuses a connection, httpx2 asks the operating system whether the socket holds
    unread data (a reply nobody asked for, or the server closing it).  The proactor event loop,
    Python's default on Windows, keeps a read posted on every connection even while nobody reads:
    such data is taken out of the socket at once and waits inside the loop, where that question
    cannot see it, so httpx2 would send the next request and read that data as its answer.
    """
    proactor = getattr(asyncio, "ProactorEventLoop", None)  # only on Windows
    return proactor is None or not isinstance(loop, proactor)


def _surplus(pool: Any) -> bytes | None:
    """What the instrument sent beyond the response just read, on a connection that is kept.

    httpx2 leaves such bytes in the parser of the idle connection and takes them for the start of
    the next response.  It offers no public way to ask for them, so this looks into its connection
    pool.  ``None`` means that this did not work (the internals have changed); the caller then
    gives the connection up instead of trusting it.
    """
    try:
        surplus = b""
        for connection in pool._pool.connections:
            inner = connection._connection
            if inner is None or inner.is_closed():
                continue
            unread, _closed = inner._h11_state.trailing_data
            surplus += bytes(unread)
        return surplus
    except Exception:
        return None


def _base_url(value: object) -> tuple[SplitResult, str]:
    where = "http transport"
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            f"{where}: base_url must be an http:// or https:// URL",
            hint="For example base_url: http://192.168.1.40:31950",
        )
    text = value.strip()
    parts: SplitResult | None = None
    port: int | None = 0  # 0 stands for "not valid"
    with contextlib.suppress(ValueError):  # brackets that hold no IPv6 address, a port that is no number
        parts = urlsplit(text)
        port = parts.port
    authority = text if parts is None else parts.netloc
    if "@" in authority or (parts is not None and (parts.username is not None or parts.password is not None)):
        # Never echo the URL: it holds a password.
        raise ConfigurationError(
            f"{where}: base_url must not contain credentials (user:password@)",
            hint="Remove them from base_url and use the token setting (or headers) instead, so that they "
            "are never shown in status pages or logs.",
        )
    if (
        parts is None
        or parts.scheme.lower() not in _DEFAULT_PORTS
        or not parts.hostname
        or len(parts.hostname) > 253  # longer than any name that can be looked up
        or port == 0
        or parts.query
        or parts.fragment
        or any(ch.isspace() or not ch.isprintable() for ch in text)
    ):
        # A query string may hold a key: it is not shown.
        shown = _printable(re.split("[?#]", text, maxsplit=1)[0])[:200]
        raise ConfigurationError(
            f"{where}: base_url {shown!r} is not a valid http:// or https:// URL",
            hint="For example base_url: http://192.168.1.40:31950 or https://reader.lab.local/api/v2 "
            "(no query string).",
        )
    if any(segment in (".", "..") for segment in parts.path.split("/")):
        raise ConfigurationError(
            f"{where}: base_url must not contain '.' or '..' segments",
            hint="Write the path out, for example /api/v2.",
        )
    return parts, text


# -- the emulator ---------------------------------------------------------------


class EmulatedHttpTransport(BaseHttpTransport):
    """An HTTP transport whose server is a Python function - for simulators and tests.

    ``handler(request)`` gets an :class:`HttpRequest` and returns (or, if it is
    ``async``, returns when awaited) one of:

    * an :class:`HttpResponse`;
    * a tuple ``(status, json_body)``; a ``json_body`` of ``None`` means an empty body;
    * any other JSON-compatible value, sent with status 200.

    A handler that raises a labmux error makes the request raise it, which is
    how an emulator plays an instrument fault: a
    :class:`~labmux.errors.CommunicationError` (other than a timeout) also marks
    the transport as lost, exactly as a dropped connection does on the real
    transport.  Any other exception is reported as a
    :class:`~labmux.errors.DriverError`, since it is a bug in the emulator.

    Requests are validated and answered with the same rules and errors as
    :class:`HttpTransport` (status checks, time limits, one exchange at a
    time), and every request is kept in :attr:`requests` for assertions.
    A sync handler must not block: it runs on the event loop.

    :param handler: the emulated server.
    :param timeout_s: default time limit of a request (default 10).
    :param base_url: the address the emulator pretends to have (default ``http://emulator.invalid``);
        only used to decide whether an absolute URL belongs to it.
    """

    simulated = True

    def __init__(
        self, handler: HttpHandler, *, timeout_s: float = 10.0, base_url: str = "http://emulator.invalid"
    ) -> None:
        super().__init__(timeout_s=timeout_s, where="emulated http transport")
        if not callable(handler):
            raise ConfigurationError(
                "emulated http transport: handler must be callable",
                hint="Pass a function taking an HttpRequest and returning a response.",
            )
        self.handler = handler
        self._base, self.base_url = _base_url(base_url)
        #: Every request received, in order.
        self.requests: list[HttpRequest] = []
        self._generation = 0
        #: Set by close(): wakes a request whose async handler is still at work (one per opening,
        #: so that it belongs to the event loop of that opening).
        self._closing = asyncio.Event()

    def __repr__(self) -> str:
        return f"EmulatedHttpTransport(handler={getattr(self.handler, '__qualname__', type(self.handler).__name__)})"

    def _resolve(self, path: str) -> str:
        return _relative_path(path, self._base, self._base.path)

    async def _open(self) -> None:
        self._failure = None
        self._generation += 1
        self._closing = asyncio.Event()

    async def _close(self) -> None:
        self._failure = None
        self._generation += 1
        self._closing.set()

    async def _until_closed(self, pending: Awaitable[Any], closing: asyncio.Event, where: str) -> Any:
        """Await what an async handler returned, unless the transport is closed first.

        As on the real transport, close() ends a request in progress at once: the handler is
        cancelled, and a transport that is opened again does not wait for it.
        """
        work: asyncio.Future[Any] = asyncio.ensure_future(pending)
        closed = asyncio.ensure_future(closing.wait())
        try:
            await asyncio.wait({work, closed}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            # Time limit or cancellation: the handler unwinds before the next exchange may start.
            work.cancel()
            closed.cancel()
            await asyncio.wait({work})
            raise
        closed.cancel()
        if not work.done():
            work.cancel()
            await asyncio.wait({work})
            raise CommunicationError(
                f"{where}: the transport was closed during the request", hint=_CLOSED_HINT
            )
        return work.result()

    async def _exchange(self, request: HttpRequest, timeout_s: float) -> HttpResponse:
        where = _label(request.method, request.path)
        generation = self._generation
        self.requests.append(request)
        try:
            result = self.handler(request)
            if inspect.isawaitable(result):
                result = await self._until_closed(result, self._closing, where)
        except CommandTimeoutError:
            raise
        except CommunicationError as exc:
            if generation != self._generation:
                # Closed meanwhile, and perhaps open again: this failure belongs to the old connection.
                raise CommunicationError(
                    f"{where}: the transport was closed during the request", hint=_CLOSED_HINT
                ) from None
            raise self._lost(exc) from None
        except (LabmuxError, TimeoutError):
            raise
        except Exception as exc:
            raise DriverError(
                f"{where}: the emulator's handler failed: {type(exc).__name__}: {_reason(exc, self._redact)}",
                hint="This is a bug in the emulator, not in the request.",
            ) from exc
        if generation != self._generation:
            raise CommunicationError(
                f"{where}: the transport was closed during the request", hint=_CLOSED_HINT
            )
        return _as_response(result, where)

    def describe(self) -> dict[str, Any]:
        handler = getattr(self.handler, "__qualname__", type(self.handler).__name__)
        return {"type": "emulated-http", "handler": handler, "timeout_s": self.timeout_s}


def _as_response(result: Any, where: str) -> HttpResponse:
    if isinstance(result, HttpResponse):
        # A copy: an emulator may hand out one response object for many requests, and each request
        # gets its own, as from a real server (request() records on it which request it answers).
        return HttpResponse(result.status, headers=result.headers, content=result.content)
    if isinstance(result, tuple):
        if len(result) != 2 or isinstance(result[0], bool) or not isinstance(result[0], int):
            raise DriverError(
                f"{where}: the emulator returned a tuple that is not (status, json_body)",
                hint="Return (200, {...}), a JSON-compatible body or an HttpResponse.",
            )
        status, body = result
        if body is None:
            return HttpResponse(status)
        return HttpResponse.of_json(body, status)
    return HttpResponse.of_json(result)
