"""The request gate of the operator console.

The console is the one HTTP surface through which a person approves what a
model asked for, stops the lab and resets the emergency stop.  A mistake here
hands those powers to a web page the operator happens to have open, or to the
model.  So every request passes one gate before any handler sees it, the gate
is written as plain functions over header dictionaries (the tests call them
with tables of request vectors), and whatever it does not recognise it
refuses.

The checks, in the order they are applied (:func:`check_request`, then
:meth:`Authenticator.authenticate`):

1. **Host** must be one of the configured ``host:port`` values, exactly.
   This is the defence against DNS rebinding: a rebound page reaches the
   socket, but its requests carry the attacker's host name.  421 otherwise.
2. **Origin**, when present, must be this console's own origin - the scheme
   the console is served with plus the ``Host`` of the same request - or the
   configured public address (see below).  Another port on localhost is
   another origin; ``null`` is refused.  403 otherwise.
3. **Fetch metadata**: when the browser says where a request comes from
   (``Sec-Fetch-Site``), it must be ``same-origin``; ``none`` (typed address,
   bookmark, link from the terminal) is accepted only for a top-level
   navigation to the page itself.  ``same-site`` is not enough: every port on
   localhost is the same site.  (With a public address - see below - a
   top-level navigation to the page is accepted from another site too.)
4. **Methods**: GET and HEAD never change state.  POST and DELETE must carry
   ``Content-Type: application/json`` (415) - which no HTML form can send and
   no cross-origin script can send without a preflight - and a body of at
   most 64 KiB (413).  OPTIONS is answered 403: there are no CORS headers
   here, so no preflight can succeed.  The two requests to stop - ``POST
   /api/estop`` and ``POST /api/devices/{id}/stop`` - are the exception: a
   request to stop is never refused over the form of its body, so neither its
   content type nor its size is judged (a watchdog script that sends a long
   log excerpt as the reason, or forgets the header, must still stop the
   lab).  Their handlers read at most 64 KiB of it and take a ``reason`` from
   it if it is a JSON object, and ignore it otherwise.  Every other check
   applies to them as to any request: Host, Origin, fetch metadata and the
   authentication.  This gives away nothing the content-type rule protects:
   a cross-site form carries a foreign ``Origin`` or ``Sec-Fetch-Site`` and
   is refused for that, and the worst a stop can do is stop the lab.
5. **Authentication** of everything under ``/api/`` except the sign-in
   itself: ``Authorization: Bearer <operator token>`` (programs: the labmux
   command line), or the session cookie.  A cookie is ambient - the browser
   attaches it by itself - so it counts only when the request demonstrably
   comes from the console's own page.  The brief for this module says "a
   request without Origin is accepted only with the bearer header"; browsers,
   however, send no ``Origin`` with same-origin GET requests (``fetch`` and
   ``EventSource`` alike).  The rule implemented is therefore: a cookie on a
   state-changing request needs ``Origin`` (browsers always send it there); a
   cookie on GET or HEAD needs ``Origin`` or ``Sec-Fetch-Site: same-origin``
   (a header page scripts cannot set).  A request with neither is not a
   browser's and needs the bearer header.  401 otherwise.

**The public address.**  Behind a proxy that forwards a port under another
address - GitHub Codespaces serves port 8765 as
``https://<codespace>-8765.app.github.dev`` - the browser's ``Origin`` is that
address, and the ``Host`` the console receives is either that address or
``localhost:8765``, depending on the proxy.  The operator says so explicitly
(``server.public_url`` or ``--public-url``), and the setting does exactly two
things to the gate: the address's ``host[:port]`` joins the allowed ``Host``
values, and its origin joins the accepted origins (with any allowed
``Host``).  Every other check stays as it is.  No proxy header
(``X-Forwarded-Host``, ``X-Forwarded-Proto``, ``Forwarded``, ...) is read for
any decision: whoever can reach the socket can write them.  An ``https``
public address also makes the session cookie ``Secure`` - the console itself
sees plain http when the proxy ends TLS, so its own scheme cannot tell.  One
more thing follows from being opened through someone else's page: with a
public address, a top-level navigation to the page itself (a GET of the
document, nothing else) is accepted whatever site started it, because the
sign-in link is then clicked in a web page - the terminal of a Codespace -
and not typed into the address bar.  The API stays closed to other sites.

The operator token is kept only as a digest and compared in constant time.
Session ids are random, unrelated to the token, live in memory with the
operator's self-declared name, and die with the process or after twelve hours
without a request (an open event stream counts as requests: a page that is
open keeps its session).  Nothing in this module logs or returns a token, a
cookie value or an ``Authorization`` header.

Two things here are deliberately *not* done, because whoever can reach the
socket could use them to take the console - and with it the stop button -
away from the operator:

* The limit on failed sign-ins never refuses the right token.  Five wrong
  attempts a minute are answered and recorded; further wrong ones get 429 and
  no record (a flood of guesses must not become a flood of audit records).
  What stands between a guesser and the console is the 256 bits of the token,
  not the limit; a limit that also locked out the right token would let any
  local program lock the operator out with one request every twelve seconds.
* A second ``labmux_session`` cookie does not make a request ambiguous.
  Cookies are shared between all ports of a host, so another local web
  application can plant one (with a narrower path, it is even sent first).
  Every value is looked up; ids cannot be guessed, so only a session that
  really exists is found.

Starlette is not imported here: :class:`GateMiddleware` is a pure ASGI
callable, so the gate can be tested, and reasoned about, without a framework.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from labmux.errors import ConfigurationError, InvalidParametersError

__all__ = [
    "CONTENT_SECURITY_POLICY",
    "IDENTITY_KEY",
    "MAX_BODY_BYTES",
    "OPERATOR_HEADER",
    "PAGE_PATHS",
    "SESSION_COOKIE",
    "Authenticator",
    "GateMiddleware",
    "GatePolicy",
    "Identity",
    "Refusal",
    "Session",
    "SessionStore",
    "SignInLimiter",
    "authentication_required",
    "check_fetch_metadata",
    "check_host",
    "check_method",
    "check_origin",
    "check_request",
    "clear_cookie_header",
    "create_token",
    "is_api_path",
    "is_stop_request",
    "parse_public_url",
    "request_headers",
    "security_headers",
    "session_cookie_header",
    "validate_operator_name",
    "validate_token",
]

log = logging.getLogger(__name__)

#: Name of the session cookie.
SESSION_COOKIE = "labmux_session"
#: Header with which a program that authenticates with the bearer token names the person it acts for.
OPERATOR_HEADER = "x-labmux-operator"
#: Largest request body accepted, in bytes.
MAX_BODY_BYTES = 64 * 1024
#: A session that made no request for this long is gone.
SESSION_IDLE_S = 12 * 3600.0
#: Failed sign-ins allowed per window; the next attempt is answered 429.
SIGNIN_FAILURES = 5
SIGNIN_WINDOW_S = 60.0
#: Sessions kept at once; beyond that the one unused for longest is dropped.
MAX_SESSIONS = 32
MAX_NAME_CHARS = 64
MIN_TOKEN_CHARS = 16
#: How many values sent under the session cookie's name are looked up.  A browser sends
#: at most one per path prefix of the request (the more specific first, the console's own
#: last), which is under ten for every path of the API.
_MAX_COOKIE_VALUES = 32
#: Where the gate leaves the authenticated :class:`Identity` in the ASGI scope.
IDENTITY_KEY = "labmux.identity"
#: The paths that serve the page itself (the only ones a typed address may open).
PAGE_PATHS = frozenset({"/", "/index.html"})

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

_SAFE_METHODS = frozenset({"GET", "HEAD"})
_STOP_PATH = re.compile(r"/api/devices/[^/]+/stop")
_CHANGING_METHODS = frozenset({"POST", "DELETE"})
_HOST_RE = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9]([a-z0-9.-]*[a-z0-9])?)(:[0-9]{1,5})?")
_UNSPECIFIED_HOSTS = ("0.0.0.0", "[::]", "[::0]", "[0:0:0:0:0:0:0:0]")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{20,128}")
_MARKUP = frozenset("<>&\"'")
#: Headers of which a second copy makes a request ambiguous: such a request is refused.
_SINGLE_HEADERS = frozenset(
    {
        "host",
        "origin",
        "authorization",
        "content-type",
        "content-length",
        "sec-fetch-site",
        "sec-fetch-mode",
        "sec-fetch-dest",
        OPERATOR_HEADER,
    }
)

_Scope = MutableMapping[str, Any]
_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]
_App = Callable[[_Scope, _Receive, _Send], Awaitable[None]]


def create_token() -> str:
    """A new operator token: 256 random bits, URL-safe.  The caller decides where it is shown."""
    return secrets.token_urlsafe(32)


def validate_token(token: object, what: str = "operator_token") -> str:
    """Check that ``token`` can serve as a credential; raises :class:`ConfigurationError` if not.

    The error never repeats the value.
    """
    if (
        not isinstance(token, str)
        or len(token) < MIN_TOKEN_CHARS
        or not all(33 <= ord(char) <= 126 for char in token)
    ):
        raise ConfigurationError(
            f"{what} is not usable: it needs at least {MIN_TOKEN_CHARS} printable ASCII characters "
            "without spaces",
            hint="Generate one with labmux.web.create_token().",
        )
    return token


def validate_operator_name(value: object) -> str:
    """The operator's self-declared name as it will be recorded, or :class:`InvalidParametersError`.

    One to 64 printable characters after stripping.  Control and formatting
    characters and the characters that mean something to markup
    (``< > & " '``) are refused rather than escaped: the name appears in the
    audit log, in approval records and in every front end that shows them.
    """
    hint = (
        f"Use 1 to {MAX_NAME_CHARS} printable characters without < > & \" ' - for example your name "
        "or initials. The name is a label for the record; the token is what authenticates."
    )
    if not isinstance(value, str):
        raise InvalidParametersError("the operator's name must be text", hint=hint)
    name = value.strip()
    if not name:
        raise InvalidParametersError("the operator's name is empty", hint=hint)
    if len(name) > MAX_NAME_CHARS:
        raise InvalidParametersError(
            f"the operator's name is longer than {MAX_NAME_CHARS} characters", hint=hint
        )
    if not name.isprintable() or any(char in _MARKUP for char in name):
        raise InvalidParametersError(
            "the operator's name contains characters that are not accepted", hint=hint
        )
    return name


# -- what the gate answers ------------------------------------------------------------------------


@dataclass(frozen=True)
class Refusal:
    """Why a request is not served: an HTTP status and the error body that goes with it."""

    status: int
    type: str
    message: str
    hint: str
    headers: tuple[tuple[str, str], ...] = ()

    def body(self) -> dict[str, Any]:
        """The JSON error body, in the shape of every error of the console's API."""
        return {"error": {"type": self.type, "message": self.message, "hint": self.hint}}


_PUBLIC_URL_HINT = (
    "Give the address people open in the browser, scheme and host only, for example "
    "https://my-codespace-8765.app.github.dev - no path, no query, no user name or password."
)


def parse_public_url(url: object) -> tuple[str, str]:
    """The origin (``https://name[:port]``) and the ``Host`` value (``name[:port]``) of a public address.

    The default port of the scheme is left out of both, as browsers leave it
    out of ``Origin`` and ``Host``.  A trailing ``/`` is accepted.

    :raises ConfigurationError: not an http or https URL with a host, or
        with a path, a query, a fragment or credentials in it.
    """
    import urllib.parse

    if not isinstance(url, str) or not url.strip():
        raise ConfigurationError("the public URL of the console is empty or not text", hint=_PUBLIC_URL_HINT)
    text = url.strip()
    shown = text[:80]
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise ConfigurationError(
            f"the public URL of the console cannot be read: {shown!r}", hint=_PUBLIC_URL_HINT
        ) from None
    scheme = parts.scheme.lower()
    name = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not name:
        raise ConfigurationError(
            f"the public URL of the console must be an http or https address with a host: {shown!r}",
            hint=_PUBLIC_URL_HINT,
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ConfigurationError(
            "the public URL of the console must not contain a user name or password", hint=_PUBLIC_URL_HINT
        )
    if parts.path not in ("", "/") or parts.query or parts.fragment or text.endswith(("?", "#")):
        raise ConfigurationError(
            f"the public URL of the console must not have a path, query or fragment: {shown!r}",
            hint=_PUBLIC_URL_HINT,
        )
    in_url = f"[{name}]" if ":" in name else name
    host = in_url if port is None or port == (443 if scheme == "https" else 80) else f"{in_url}:{port}"
    bare = host.rsplit(":", 1)[0] if re.search(r":[0-9]+$", host) else host
    if not _HOST_RE.fullmatch(host) or bare in _UNSPECIFIED_HOSTS or bare.endswith("."):
        raise ConfigurationError(
            f"the public URL of the console names a host that cannot be matched exactly: {shown!r}",
            hint=_PUBLIC_URL_HINT,
        )
    return f"{scheme}://{host}", host


@dataclass(frozen=True)
class GatePolicy:
    """What the gate compares requests with.  Build it with :meth:`create`."""

    #: Accepted ``Host`` values, lower case.
    allowed_hosts: frozenset[str]
    #: The console is served over TLS: its origin is ``https://...``.
    secure: bool = False
    max_body_bytes: int = MAX_BODY_BYTES
    #: The origin of the public address people open (``https://name``), if one is set:
    #: accepted as ``Origin`` with any allowed ``Host``.  See the module docstring.
    public_origin: str | None = None

    @classmethod
    def create(
        cls,
        allowed_hosts: Iterable[str],
        *,
        secure: bool = False,
        max_body_bytes: int = MAX_BODY_BYTES,
        public_url: str | None = None,
    ) -> GatePolicy:
        """Validate ``allowed_hosts`` (exact ``host:port`` values) and build the policy.

        ``public_url``: the address people open when a proxy forwards the
        console (:func:`parse_public_url`); its host joins the allowed hosts
        and its origin the accepted origins.

        :raises ConfigurationError: for an empty list, for anything that is
            not a plain host name with an optional port (schemes, paths and
            wildcards match nothing a browser sends), and for the unspecified
            addresses (``0.0.0.0``): a console that answers to those answers
            to web pages that guess them.  Also for a ``public_url`` that is
            not a plain http or https address.
        """
        if isinstance(allowed_hosts, (str, bytes)):
            raise ConfigurationError(
                "allowed_hosts must be a list of 'host:port' values, not a single string",
                hint="For example ['127.0.0.1:8765', 'localhost:8765'].",
            )
        public_origin: str | None = None
        if public_url is not None:
            public_origin, public_host = parse_public_url(public_url)
            allowed_hosts = [*allowed_hosts, public_host]
        hosts: set[str] = set()
        for entry in allowed_hosts:
            text = entry.lower() if isinstance(entry, str) else ""
            name = text.rsplit(":", 1)[0] if re.search(r":[0-9]+$", text) else text
            if not _HOST_RE.fullmatch(text) or name in _UNSPECIFIED_HOSTS or name.endswith("."):
                raise ConfigurationError(
                    f"allowed_hosts has an entry that cannot be matched exactly: {str(entry)[:80]!r}",
                    hint="List the exact 'host:port' values people type into the address bar, for "
                    "example '127.0.0.1:8765' and 'localhost:8765'. No scheme, no path, no wildcard, "
                    "and not 0.0.0.0.",
                )
            hosts.add(text)
        if not hosts:
            raise ConfigurationError(
                "allowed_hosts is empty, so the console would refuse every request",
                hint="Pass the 'host:port' values the console is reached under, for example "
                "['127.0.0.1:8765', 'localhost:8765'].",
            )
        return cls(
            frozenset(hosts), secure=secure, max_body_bytes=max_body_bytes, public_origin=public_origin
        )

    @property
    def scheme(self) -> str:
        return "https" if self.secure else "http"

    @property
    def cookies_secure(self) -> bool:
        """Do cookies need the ``Secure`` attribute?  When the console or its public address is https."""
        return self.secure or (self.public_origin or "").startswith("https://")


def is_api_path(path: str) -> bool:
    """Is ``path`` part of the JSON API (everything under ``/api``)?"""
    return path == "/api" or path.startswith("/api/")


def is_stop_request(method: str, path: str) -> bool:
    """Is this a request to stop (the emergency stop, or one device)?  Its body is not judged (step 4)."""
    return method == "POST" and (path == "/api/estop" or _STOP_PATH.fullmatch(path) is not None)


def authentication_required(method: str, path: str) -> bool:
    """Everything under ``/api`` needs an authenticated operator, except the sign-in request itself."""
    return is_api_path(path) and not (method == "POST" and path == "/api/session")


# -- the checks, as plain functions over header dictionaries (lower-case names) ---------------------


def check_host(headers: Mapping[str, str], policy: GatePolicy) -> Refusal | None:
    """Step 1: the ``Host`` header must be one of the allowed values, exactly."""
    host = headers.get("host")
    if host is not None and host.lower() in policy.allowed_hosts:
        return None
    return Refusal(
        421,
        "misdirected_request",
        "this console does not answer under the host name the request was sent to",
        "Open the console under the address labmux printed when it started, "
        "for example http://127.0.0.1:8765.",
    )


def check_origin(headers: Mapping[str, str], policy: GatePolicy) -> Refusal | None:
    """Step 2: an ``Origin`` header, if there is one, must name this console's own origin."""
    origin = headers.get("origin")
    if origin is None:
        return None
    host = headers.get("host", "").lower()
    # Under the public name the only own origin is the public address itself (https, as configured):
    # the scheme the console sees behind a TLS-ending proxy says nothing about what the browser opened.
    public_host = policy.public_origin.split("://", 1)[1] if policy.public_origin else None
    own = f"{policy.scheme}://{host}" if host != public_host else None
    if host in policy.allowed_hosts and origin.lower() in (own, policy.public_origin):
        return None
    return Refusal(
        403,
        "foreign_origin",
        "the request comes from another origin than this console's own page",
        "Only the console's own page may call its API. Open the console itself; a page from "
        "another site, another port, a file or a sandboxed frame is refused.",
    )


def check_fetch_metadata(
    method: str, path: str, headers: Mapping[str, str], *, public: bool = False
) -> Refusal | None:
    """Step 3: when the browser says where a request comes from, it must be this console's page.

    ``public``: a public address is configured.  Then a top-level navigation
    to the page itself is accepted from another site as well: behind a
    forwarding proxy the sign-in link is opened from a page - the terminal
    of GitHub Codespaces runs in the editor's page, and its links and the
    "open in browser" of its ports panel are navigations that page starts.
    The page is static and holds no secret, a navigation cannot read it, and
    every request the page then makes is its own (``same-origin``).
    """
    site = headers.get("sec-fetch-site")
    if site is None:
        return None
    site = site.strip().lower()
    if site == "same-origin":
        return None
    if (
        (site == "none" or (public and site in ("same-site", "cross-site")))
        and method in _SAFE_METHODS
        and path in PAGE_PATHS
        and headers.get("sec-fetch-mode", "navigate").strip().lower() == "navigate"
        and headers.get("sec-fetch-dest", "document").strip().lower() == "document"
    ):
        return None  # a typed address, a bookmark, the link from the terminal
    return Refusal(
        403,
        "cross_site_request",
        "the browser reports that this request does not come from the console's own page",
        "Open the console by typing or pasting its address into the address bar. Requests "
        "started by other sites or other local web applications are refused.",
    )


def check_method(
    method: str, headers: Mapping[str, str], policy: GatePolicy, *, stop: bool = False
) -> Refusal | None:
    """Step 4: safe methods pass; state changes are JSON of bounded size; nothing else is spoken.

    ``stop``: the request is one to stop (:func:`is_stop_request`); its body is
    not judged, neither its content type nor its size.
    """
    if method in _SAFE_METHODS:
        return None
    if method == "OPTIONS":
        return Refusal(
            403,
            "preflight_refused",
            "this console answers no cross-origin preflight",
            "The API is for the console's own page and for programs that hold the operator "
            "token; it sends no CORS headers.",
        )
    if method not in _CHANGING_METHODS:
        return Refusal(
            405,
            "method_not_allowed",
            "the console's API speaks GET, HEAD, POST and DELETE only",
            "Use POST (or DELETE) with a JSON body for requests that change something.",
            headers=(("Allow", "GET, HEAD, POST, DELETE"),),
        )
    if stop:
        return None  # a request to stop is never refused over the form of its body
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return Refusal(
            415,
            "unsupported_media_type",
            "requests that change something must be sent as application/json",
            "Send the header 'Content-Type: application/json' and a JSON object as the body "
            "({} if there is nothing to say).",
        )
    length = headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit():
            return Refusal(
                400,
                "bad_request",
                "the Content-Length header is not a number",
                "Send the length of the body in bytes.",
            )
        if int(length) > policy.max_body_bytes:
            return _too_large(policy.max_body_bytes)
    return None


def _too_large(limit: int) -> Refusal:
    return Refusal(
        413,
        "body_too_large",
        f"the request body is larger than {limit} bytes",
        "No request to the console needs that much; check how the body was built.",
    )


def check_request(method: str, path: str, headers: Mapping[str, str], policy: GatePolicy) -> Refusal | None:
    """Steps 1 to 4 in order: the first check that fails decides.  ``None`` means: go on to authentication."""
    return (
        check_host(headers, policy)
        or check_origin(headers, policy)
        or check_fetch_metadata(method, path, headers, public=policy.public_origin is not None)
        or check_method(method, headers, policy, stop=is_stop_request(method, path))
    )


def security_headers(path: str, *, refused: bool = False) -> list[tuple[str, str]]:
    """The headers that go on every response of the console."""
    headers = [
        ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Cross-Origin-Opener-Policy", "same-origin"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
        ("X-Frame-Options", "DENY"),
    ]
    if refused or is_api_path(path) or path in PAGE_PATHS:
        headers.append(("Cache-Control", "no-store"))
    else:
        headers.append(("Cache-Control", "no-cache"))
    return headers


def session_cookie_header(session_id: str, *, secure: bool) -> str:
    """The ``Set-Cookie`` value that starts a session."""
    return f"{SESSION_COOKIE}={session_id}; HttpOnly; SameSite=Strict; Path=/" + (
        "; Secure" if secure else ""
    )


def clear_cookie_header(*, secure: bool) -> str:
    """The ``Set-Cookie`` value that ends a session in the browser."""
    return f"{SESSION_COOKIE}=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if secure else "")


def request_headers(raw: Iterable[tuple[bytes, bytes]]) -> dict[str, str] | Refusal:
    """ASGI headers as a dictionary with lower-case names.

    A second copy of a header the gate decides on (``Host``, ``Origin``,
    ``Authorization``, ...) makes the request ambiguous - which copy did the
    browser mean, which one will the next layer read? - and is refused.
    Several ``Cookie`` headers are legitimate and are joined.
    """
    headers: dict[str, str] = {}
    for raw_name, raw_value in raw:
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1").strip()
        if name in headers:
            if name in _SINGLE_HEADERS:
                return Refusal(
                    400,
                    "bad_request",
                    f"the request carries the {name} header more than once",
                    "Send each of these headers exactly once.",
                )
            separator = "; " if name == "cookie" else ", "
            value = f"{headers[name]}{separator}{value}"
        headers[name] = value
    return headers


# -- sessions and sign-in ---------------------------------------------------------------------------


@dataclass
class Session:
    """One signed-in browser (or, for the store's ``bearer`` record, every program with the token)."""

    id: str
    #: The operator's self-declared name: a label for the record, not a credential.
    operator: str
    created: float
    last_seen: float
    #: Approval id -> when this session was first sent that request.  A high-risk request
    #: cannot be approved before it has been in front of the person for a moment.
    shown: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Identity:
    """Who makes an authenticated request."""

    operator: str
    via: Literal["cookie", "bearer"]
    session: Session


class SessionStore:
    """Sessions in memory: random ids, an idle limit, a bounded number.

    :param clock: monotonic seconds; injected by tests.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_s: float = SESSION_IDLE_S,
        max_sessions: int = MAX_SESSIONS,
    ) -> None:
        self._clock = clock
        self.idle_s = idle_s
        self.max_sessions = max_sessions
        self._sessions: dict[str, Session] = {}
        now = clock()
        #: What requests authenticated with the bearer token share (they have no cookie).
        #: It is not in the table of sessions: no cookie value leads to it.
        self.bearer = Session(id="bearer", operator="operator", created=now, last_seen=now)

    def __len__(self) -> int:
        return len(self._sessions)

    def create(self, operator: str) -> Session:
        """Start a session for ``operator`` (already validated) and return it."""
        now = self._clock()
        self._expire(now)
        while len(self._sessions) >= self.max_sessions:
            oldest = min(self._sessions.values(), key=lambda session: session.last_seen)
            del self._sessions[oldest.id]
        session = Session(id=secrets.token_urlsafe(32), operator=operator, created=now, last_seen=now)
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        """The live session with this id, or ``None``.  Using a session keeps it alive."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            return None
        now = self._clock()
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if now - session.last_seen > self.idle_s:
            del self._sessions[session_id]
            return None
        session.last_seen = now
        return session

    def keep(self, session: Session) -> bool:
        """Is ``session`` still signed in?  If so, this counts as a use of it.

        For what stays open instead of asking again - an event stream: while
        a page has one open its session does not idle out (a page that has
        been open all night must still be able to stop the lab), and when the
        session has ended - signed out, expired, pushed out by newer ones -
        the stream is told so and ends too.
        """
        if session is self.bearer:
            return True
        if self._sessions.get(session.id) is not session:
            return False
        session.last_seen = self._clock()
        return True

    def end(self, session_id: str) -> Session | None:
        """Sign a session out.  Returns it if it existed."""
        return self._sessions.pop(session_id, None)

    def clear(self) -> None:
        self._sessions.clear()

    def _expire(self, now: float) -> None:
        for session_id in [s.id for s in self._sessions.values() if now - s.last_seen > self.idle_s]:
            del self._sessions[session_id]


class SignInLimiter:
    """At most ``failures`` failed sign-ins per ``window_s`` are answered and recorded, for the whole process.

    Per process and not per address: the console is a single-operator surface
    on loopback, where every caller has the same address.  For the same reason
    it never stands in the way of the right token: see the module docstring.
    """

    def __init__(
        self,
        *,
        failures: int = SIGNIN_FAILURES,
        window_s: float = SIGNIN_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failures = failures
        self.window_s = window_s
        self._clock = clock
        self._failed: deque[float] = deque()

    def retry_after(self) -> float:
        """Seconds until another attempt is looked at; ``0.0`` if one may be made now."""
        now = self._clock()
        while self._failed and now - self._failed[0] >= self.window_s:
            self._failed.popleft()
        if len(self._failed) < self.failures:
            return 0.0
        return max(0.0, self._failed[0] + self.window_s - now)

    def failed(self) -> None:
        """Note one failed attempt."""
        self._failed.append(self._clock())


def _session_cookies(headers: Mapping[str, str]) -> list[str]:
    """Every value sent under the session cookie's name, in order, each once (at most a handful).

    More than one is not a reason to refuse: see the module docstring.
    """
    values: list[str] = []
    for part in headers.get("cookie", "").split(";"):
        name, found, value = part.strip().partition("=")
        value = value.strip()
        if found and name == SESSION_COOKIE and value and value not in values:
            values.append(value)
            if len(values) == _MAX_COOKIE_VALUES:
                break
    return values


def _unauthenticated(message: str, hint: str) -> Refusal:
    return Refusal(401, "unauthenticated", message, hint, headers=(("WWW-Authenticate", "Bearer"),))


class Authenticator:
    """Step 5 of the gate, and the sign-in: who is this, and may they be here?

    :param operator_token: the operator's credential.  Only its digest is kept.
    :param sessions: where sessions live.
    :param limiter: the brake on failed sign-ins.
    :param on_failure: called with ``via`` (``"signin"`` or ``"bearer"``) and
        nothing else for every failed attempt that was looked at - never with
        what was attempted.  The console records it in the audit log.
    """

    def __init__(
        self,
        operator_token: str,
        *,
        sessions: SessionStore | None = None,
        limiter: SignInLimiter | None = None,
        on_failure: Callable[[str], None] | None = None,
    ) -> None:
        self._digest = hashlib.sha256(validate_token(operator_token).encode("ascii")).digest()
        self.sessions = sessions if sessions is not None else SessionStore()
        self.limiter = limiter if limiter is not None else SignInLimiter()
        self._on_failure = on_failure

    def token_matches(self, supplied: object) -> bool:
        """Constant-time comparison of ``supplied`` with the operator token."""
        if not isinstance(supplied, str):
            return False
        digest = hashlib.sha256(supplied.encode("utf-8", "surrogatepass")).digest()
        return hmac.compare_digest(digest, self._digest)

    def _note_failure(self, via: str) -> None:
        # Recorded only while the limiter still looks at attempts: a flood of wrong guesses
        # must not become a flood of audit records.
        if self.limiter.retry_after() > 0:
            return
        self.limiter.failed()
        if self._on_failure is not None:
            try:
                self._on_failure(via)
            except Exception:
                log.exception("could not record a failed authentication")

    def sign_in(self, token: object, operator: object) -> Session | Refusal:
        """Check the token, then the name, and start a session.

        The right token always signs in: the limit on failed attempts is not
        a way to lock the operator out (see the module docstring).  A wrong
        one is answered 401 and recorded while the limit is not reached, and
        429 with ``Retry-After`` - without a record - once it is.  The name is
        validated only after the token: who does not hold the token learns
        nothing about names.

        :raises InvalidParametersError: the token was right and the name is not acceptable.
        """
        if self.token_matches(token):
            return self.sessions.create(validate_operator_name(operator))
        wait = self.limiter.retry_after()
        if wait > 0:
            seconds = max(1, math.ceil(wait))
            return Refusal(
                429,
                "too_many_attempts",
                "too many failed sign-in attempts; this one was not correct either",
                f"Wait {seconds} s before trying another code - or use the sign-in link labmux printed "
                "on the operator's terminal, which is accepted at any time.",
                headers=(("Retry-After", str(seconds)),),
            )
        self._note_failure("signin")
        return _unauthenticated(
            "the sign-in code is not correct",
            "Use the sign-in link labmux printed on the operator's terminal when it started "
            "(or run 'labmux console'). The code changes every time labmux starts.",
        )

    def authenticate(self, method: str, headers: Mapping[str, str]) -> Identity | Refusal:
        """Who is making this ``/api`` request?  See the module docstring for the rule."""
        authorization = headers.get("authorization")
        if authorization is not None:
            scheme, _, credential = authorization.partition(" ")
            if scheme.lower() == "bearer" and self.token_matches(credential.strip()):
                name = headers.get(OPERATOR_HEADER)
                try:
                    operator = (
                        validate_operator_name(name) if name is not None else self.sessions.bearer.operator
                    )
                except InvalidParametersError as exc:
                    return Refusal(400, "invalid_operator", exc.message, exc.hint or "")
                return Identity(operator=operator, via="bearer", session=self.sessions.bearer)
            # A credential that was presented and is wrong is a failure, whatever else the
            # request carries: the cookie is not tried instead.
            self._note_failure("bearer")
            return _unauthenticated(
                "the Authorization header does not carry the operator token of this console",
                "Programs authenticate with 'Authorization: Bearer <operator token>'. The token of "
                "the MCP endpoint is a different credential and is not accepted here.",
            )
        session: Session | None = None
        for value in _session_cookies(headers):
            session = self.sessions.get(value)
            if session is not None:
                break
        if session is None:
            return _unauthenticated(
                "this request is not signed in",
                "Sign in on the console's page with the link labmux printed on the operator's "
                "terminal, or send 'Authorization: Bearer <operator token>' from a program.",
            )
        from_own_page = "origin" in headers or (
            method in _SAFE_METHODS and headers.get("sec-fetch-site", "").strip().lower() == "same-origin"
        )
        if not from_own_page:
            return _unauthenticated(
                "a session cookie alone is not accepted from a request that does not come from "
                "the console's page",
                "Programs must send 'Authorization: Bearer <operator token>'; the cookie is for "
                "the console's own page.",
            )
        return Identity(operator=session.operator, via="cookie", session=session)


# -- the middleware -----------------------------------------------------------------------------------


class GateMiddleware:
    """Pure ASGI middleware: applies the gate to every request and the headers to every response.

    :param app: the console's own application (the API and the page).
    :param policy: what requests are compared with.
    :param authenticator: who may use ``/api``.
    :param mcp_app: an ASGI application that receives every request under
        ``/mcp`` *untouched* - same scope, no check, no added header.  It has
        its own gate and its own token (the client token), and must serve
        ``/mcp`` itself: nothing is stripped from the path.

    The authenticated :class:`Identity` is left in ``scope["labmux.identity"]``.
    WebSockets are not spoken here and are closed.
    """

    def __init__(
        self,
        app: _App,
        *,
        policy: GatePolicy,
        authenticator: Authenticator,
        mcp_app: _App | None = None,
    ) -> None:
        self.app = app
        self.policy = policy
        self.authenticator = authenticator
        self.mcp_app = mcp_app

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if self.mcp_app is not None and (path == "/mcp" or path.startswith("/mcp/")):
            await self.mcp_app(scope, receive, send)
            return
        if kind != "http":
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        scope.pop(IDENTITY_KEY, None)  # only this gate puts an identity there
        method = str(scope.get("method", "")).upper()
        refusal = self._judge(scope, method, path)
        if refusal is not None:
            await _send_refusal(send, method, path, refusal)
            return

        started = False

        async def send_with_headers(message: _Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                extra = security_headers(path)
                names = {name.lower().encode("latin-1") for name, _ in extra}
                kept = [(key, value) for key, value in message.get("headers", ()) if key.lower() not in names]
                kept += [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in extra]
                message = {**message, "headers": kept}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            if started:
                raise  # too late for an answer of our own; the server closes the connection
            log.exception("the console failed while handling %s %s", method, path)
            await _send_refusal(send, method, path, _INTERNAL_ERROR)

    def _judge(self, scope: _Scope, method: str, path: str) -> Refusal | None:
        """Every check of the gate, in order.  Leaves the identity in the scope when there is one."""
        try:
            headers = request_headers(scope.get("headers", ()))
            if isinstance(headers, Refusal):
                return headers
            refusal = check_request(method, path, headers, self.policy)
            if refusal is not None or not authentication_required(method, path):
                return refusal
            outcome = self.authenticator.authenticate(method, headers)
            if isinstance(outcome, Refusal):
                return outcome
            scope[IDENTITY_KEY] = outcome
            return None
        except Exception:
            # A gate that fails must fail closed.
            log.exception("the request gate failed for %s %s", method, path)
            return _INTERNAL_ERROR


_INTERNAL_ERROR = Refusal(
    500,
    "internal_error",
    "the console failed while handling this request",
    "This is a bug in labmux; the server's log has the details. The lab itself keeps running: "
    "check its state before repeating the request.",
)


async def _send_refusal(send: _Send, method: str, path: str, refusal: Refusal) -> None:
    body = b"" if method == "HEAD" else json.dumps(refusal.body()).encode("utf-8")
    headers: Sequence[tuple[str, str]] = [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        *refusal.headers,
        *security_headers(path, refused=True),
    ]
    await send(
        {
            "type": "http.response.start",
            "status": refusal.status,
            "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers],
        }
    )
    await send({"type": "http.response.body", "body": body})
